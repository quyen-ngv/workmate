"""How tokens and cost read in every channel (AO-72 BR-6): timeline, Telegram, CLI. web/static/team/usage.js is the same
rules for the page; both are checked against tests/fixtures/usage_format.json so they never drift apart."""

from __future__ import annotations

from typing import Any

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
UNMEASURED = "không đo được"
ESTIMATED = "(ước tính)"


def total_tokens(usage: dict[str, Any] | None) -> int:
    """Every token of a usage dict (a turn, a stage or a summary); a missing or empty count is 0."""
    return sum(int((usage or {}).get(key) or 0) for key in TOKEN_KEYS)


def format_tokens(count: int) -> str:
    """850 → "850 tok", 12345 → "12.3k tok", 1234567 → "1.2M tok"."""
    if count >= 1_000_000 or round(count / 1000, 1) >= 1000:
        return f"{count / 1e6:.1f}M tok"
    if count >= 1000:
        return f"{count / 1e3:.1f}k tok"
    return f"{count} tok"


def format_cost(usd: float) -> str:
    """0 → "$0" (a local model, or a turn that cost nothing), under a cent → "<$0.01", else "$0.42"."""
    if usd <= 0:
        return "$0"
    if usd < 0.01:
        return "<$0.01"
    return f"${usd:.2f}"


def is_unmeasured(usage: dict[str, Any] | None) -> bool:
    """A runtime reported no token count (AO-69 `unmeasured`, or `unmeasured_runs` of a summary) and nothing was
    counted: a total with one measured turn shows that turn's tokens."""
    usage = usage or {}
    return bool(usage.get("unmeasured") or usage.get("unmeasured_runs")) and not total_tokens(usage)


def usage_text(usage: dict[str, Any] | None) -> str:
    """The tokens of a usage dict as people read them, or "không đo được"."""
    return UNMEASURED if is_unmeasured(usage) else format_tokens(total_tokens(usage))


def cost_text(usage: dict[str, Any] | None, usd: float | None) -> str:
    """The cost of a usage dict: "không đo được" when the provider has no known price (a turn's `cost_unmeasured`, a
    summary's `unmeasured_runs`) and nothing was charged; "(ước tính)" after a CLI's tokens priced by the office
    (`cost_estimated`, AO-70)."""
    usage = usage or {}
    if not usd and (usage.get("cost_unmeasured") or usage.get("unmeasured_runs")):
        return UNMEASURED
    if usd and usage.get("cost_estimated"):
        return f"{format_cost(float(usd))} {ESTIMATED}"
    return format_cost(float(usd or 0))
