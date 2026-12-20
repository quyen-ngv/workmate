"""What the AI reads of a failed check (AO-23): the error lines filtered out of the command's log, within a budget,
with the path of the full log. Spotify's agents get only the filtered part of a CI log; the whole log stays a file away.

- `filter_log`: pytest's "short test summary info" block first, then the lines that mark an error (FAILED, ERROR,
  Traceback, assert, pytest's `E   ` lines, `Error:`) with the 2 lines after each; nothing matches → the last lines.
  At most DETAIL_LINES lines and DETAIL_CHARS characters.
- `render_failed`: one line per failed check (id, summary, log path) always shows; the filtered errors share what is
  left of TOTAL_CHARS, a short one leaving its unused part to the others.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

DETAIL_LINES = 40
DETAIL_CHARS = 3000
TOTAL_CHARS = 8000
CONTEXT_AFTER = 2  # lines kept after an error line: the message under a Traceback, the stack under an Error
SUMMARY_HEADER = re.compile(r"^=+ short test summary info =+\s*$")
SUMMARY_END = re.compile(r"^=+ .* =+\s*$")
ERROR_LINE = re.compile(r"FAILED|ERROR|Traceback|\bassert\b|^E {3}|Error:")
ELLIPSIS = "…"


def filter_log(text: str) -> str:
    """The error lines of a check's log, at most DETAIL_LINES lines and DETAIL_CHARS characters."""
    lines = text.splitlines()
    picked = _summary_block(lines)
    taken = set(picked)
    for index, line in enumerate(lines):
        if index in taken or not ERROR_LINE.search(line):
            continue
        for near in range(index, min(index + CONTEXT_AFTER + 1, len(lines))):
            if near not in taken:
                taken.add(near)
                picked.append(near)
    if not picked:
        picked = list(range(max(len(lines) - DETAIL_LINES, 0), len(lines)))
    kept = [lines[i] for i in picked[:DETAIL_LINES]]
    return cut("\n".join(kept), DETAIL_CHARS)


def _summary_block(lines: list[str]) -> list[int]:
    """Indexes of pytest's "short test summary info" block, its header and closing line included."""
    start = next((i for i, line in enumerate(lines) if SUMMARY_HEADER.match(line)), None)
    if start is None:
        return []
    block = [start]
    for index in range(start + 1, len(lines)):
        block.append(index)
        if SUMMARY_END.match(lines[index]):
            break
    return block


def cut(text: str, limit: int) -> str:
    """`text` when it fits in `limit` characters, else its beginning ending with an ellipsis."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    return text[: limit - len(ELLIPSIS)] + ELLIPSIS


def log_path(runs_dir: Path, run_id: str | None, output_ref: str | None) -> str | None:
    """The full log of a check (CheckRunner._save writes it under the run's folder), None when it kept none."""
    if not run_id or not output_ref:
        return None
    return str(runs_dir / run_id / output_ref)


def render_failed(checks: list[dict[str, Any]], *, budget: int = TOTAL_CHARS) -> str:
    """The failed checks for the AI, at most `budget` characters. `checks`: {id, summary, log?, detail?} each."""
    if not checks:
        return ""
    heads = [_head(check) for check in checks]
    # every part but the last is followed by a line break: count one per part, and give the last one back
    if sum(len(head) + 1 for head in heads) - 1 > budget:  # too many checks: every one keeps its id, less of its summary
        heads = [cut(head, budget // len(heads) - 1) for head in heads]
    left = budget + 1 - sum(len(head) + 1 for head in heads)
    details = [str(check.get("detail") or "").strip("\n") for check in checks]
    shares = _shares([len(detail) + 1 if detail else 0 for detail in details], left)
    parts: list[str] = []
    for head, detail, share in zip(heads, details, shares, strict=True):
        parts.append(head)
        if detail and share > 1:
            parts.append(cut(detail, share - 1))
    return "\n".join(parts)


def render_ci(checks: list[dict[str, Any]], *, budget: int = TOTAL_CHARS) -> str:
    """Red CI checks of a pull request (AO-26) in the same list: name, then state · description · link, then the error
    lines the host gave. `checks`: {name, state, description?, url?, errors?} each."""
    return render_failed(
        [
            {
                "id": check["name"],
                "summary": " · ".join(part for part in (check.get("state"), check.get("description"), check.get("url")) if part),
                "detail": check.get("errors"),
            }
            for check in checks
        ],
        budget=budget,
    )


def _head(check: dict[str, Any]) -> str:
    log = check.get("log")
    return f"- {check['id']}: {check.get('summary') or ''}" + (f"\n  log: {log}" if log else "")


def _shares(wants: list[int], total: int) -> list[int]:
    """Split `total` between the wants as evenly as it goes: a want smaller than its even part leaves the rest to the others."""
    shares = [0] * len(wants)
    waiting = [i for i in sorted(range(len(wants)), key=lambda i: wants[i]) if wants[i] > 0]
    remaining = max(total, 0)
    for done, index in enumerate(waiting):
        fair = remaining // (len(waiting) - done)
        shares[index] = min(wants[index], fair)
        remaining -= shares[index]
    return shares
