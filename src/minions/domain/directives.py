"""Binding directives of a ticket (AO-18): the notes people wrote when they passed or sent back a gate, and their
steers. Each one holds in every stage that follows, under a code CD-n numbered in the order they were given, and the
AI answers each one in the summary of stage_complete ("CD-n: <what it did>")."""

from __future__ import annotations

import re
from dataclasses import dataclass

# "CD-2: …", "- CD-2: …", "**CD-2:** …"; CD-12 does not answer CD-1
ANSWER = re.compile(r"(?im)^[ \t]*(?:[-*>][ \t]+)?(?:\*\*)?CD-(\d+)(?!\d)[ \t]*(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?[ \t]*(\S.*)?$")
CHECK = "gate_notes_addressed"


@dataclass(frozen=True)
class Directive:
    n: int
    by: str
    source: str  # "duyệt cổng requirement" | "trả lại cổng plan" | "steer ở bước build"
    text: str

    @property
    def code(self) -> str:
        return f"CD-{self.n}"


def number(items: list[tuple[str, str, str]]) -> list[Directive]:
    """(by, source, text) in the order they were given → CD-1, CD-2 …; a note that is only whitespace is none."""
    kept = [(by, source, text.strip()) for by, source, text in items if text and text.strip()]
    return [Directive(n, by, source, text) for n, (by, source, text) in enumerate(kept, 1)]


def render(directives: list[Directive], *, answer: bool) -> str:
    """The prompt block. `answer`: the stage has the check, so the AI is told how to answer each one."""
    if not directives:
        return ""
    lines = ["# Binding directives (what people said at gates and in steers; each one holds in every stage that follows)"]
    for d in directives:
        text = d.text.replace("\n", "\n  ")
        lines.append(f'- {d.code} · {d.by} · {d.source}: "{text}"')
    if answer:
        lines.append(
            f'Follow each one. In the summary of stage_complete write one line per directive: "CD-n: <how you handled it>", '
            f'or "CD-n: không có việc cần làm — <lý do>". Check {CHECK} fails while one has no answer.'
        )
    return "\n".join(lines)


def answered(summary: str) -> set[int]:
    """The CD numbers a summary answers with a line "CD-n: <something>"."""
    return {int(m.group(1)) for m in ANSWER.finditer(summary or "") if m.group(2) and m.group(2).strip(" *")}


def unanswered(directives: list[Directive], summary: str) -> list[str]:
    done = answered(summary)
    return [d.code for d in directives if d.n not in done]
