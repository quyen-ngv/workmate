"""What tokens cost, to put a price on a run the runtime reported none for: one cut off by a restart or an error
(AO-48). USD per million tokens, from platform.claude.com/docs/en/about-claude/pricing (20/12/2026). A cache write is
priced at the 1-hour rate, Claude Code's default on a subscription, except the part the runtime reports as written for
5 minutes (AO-77 BR-3). A model not listed (Kiro, which charges credits, or an older Claude) costs 0."""

from __future__ import annotations

import re
from dataclasses import dataclass

from mimions.domain.run import Usage, is_kiro


@dataclass(frozen=True)
class Price:
    input: float
    cache_write: float  # written for 5 minutes
    cache_read: float
    output: float

    @property
    def cache_write_1h(self) -> float:
        """A cache write kept for 1 hour costs twice the input."""
        return 2 * self.input


PRICES: dict[tuple[str, str], Price] = {
    ("opus", "5.5"): Price(4.0, 5.0, 0.20, 20.0),
    ("opus", "5"): Price(5.0, 6.25, 0.50, 25.0),
    ("sonnet", "5.5"): Price(2.0, 2.50, 0.10, 10.0),
    ("sonnet", "5"): Price(2.0, 2.50, 0.20, 10.0),
    ("haiku", "5.5"): Price(0.10, 0.125, 0.01, 0.50),  # prompts up to 100k tokens
    ("fable", "5.1"): Price(10.0, 12.50, 0.25, 50.0),
}
# A name without a version (the CLI's aliases "opus", "sonnet"…) runs the newest model of the family.
LATEST = {"opus": "5.5", "sonnet": "5.5", "haiku": "5.5", "fable": "5.1"}
# claude-opus-5-5, claude-sonnet-5, opus; a date after the version (claude-opus-5-20261001) is no minor version
_MODEL = re.compile(r"(opus|sonnet|haiku|fable)(?:-(\d{1,2})(?:-(\d{1,2}))?)?(?!\d)")


def price_of(model: str) -> Price | None:
    """The price of a model by its id or alias, or None when it is not in the table. A model "<prefix>:<id>" is Kiro's or
    a model provider's (AO-69: "openrouter:anthropic/claude-sonnet-5" is priced by its connection, not this table)."""
    found = _MODEL.search(model.lower()) if model and not is_kiro(model) and ":" not in model else None
    if found is None:
        return None
    family, major, minor = found.groups()
    version = LATEST[family] if major is None else (f"{major}.{minor}" if minor else major)
    return PRICES.get((family, version))


def estimate(usage: Usage) -> float:
    """About what these tokens cost in USD on usage.model (0 for a model not in the table)."""
    price = price_of(usage.model)
    if price is None:
        return 0.0
    write_5m = min(usage.cache_write_5m_tokens, usage.cache_write_tokens)
    cost = (
        usage.input_tokens * price.input
        + write_5m * price.cache_write
        + (usage.cache_write_tokens - write_5m) * price.cache_write_1h
        + usage.cache_read_tokens * price.cache_read
        + usage.output_tokens * price.output
    )
    return round(cost / 1_000_000, 6)
