"""The long output of a shell command, cut before it reaches the model (AO-76 BR-3): the last lines and the error
lines of the cut part stay, the full output goes to a file the AI can read when it needs more.

A test or build run prints thousands of lines; each one stays in the context and is read again on every later turn.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

MAX_LINES = 200
MAX_CHARS = 20_000
TAIL_LINES = 150
ERROR_LINES = 50
ERROR_WORDS = re.compile(r"error|fail|traceback|assert", re.IGNORECASE)
STREAMS = ("stdout", "stderr")  # the text keys of the Bash output; its other keys stay as they are


def shorten_output(output: Any, folder: Path, call_id: str) -> Any | None:
    """The output of a shell tool with each long text cut, in the same shape (a string, or the dict of Bash).

    Args:
        output: what the tool returned.
        folder: where the full texts are written.
        call_id: the tool call, naming the files.

    Returns:
        The output to give the model instead, or None when nothing is long enough to cut.
    """
    if isinstance(output, str):
        return _shorten(output, folder / f"output-{call_id}.txt")
    if not isinstance(output, dict):
        return None
    cut = {}
    for stream in STREAMS:
        text = output.get(stream)
        if isinstance(text, str) and (short := _shorten(text, folder / f"output-{call_id}-{stream}.txt")) is not None:
            cut[stream] = short
    return {**output, **cut} if cut else None


def _shorten(text: str, full_file: Path) -> str | None:
    lines = text.splitlines()
    if len(lines) <= MAX_LINES and len(text) <= MAX_CHARS:
        return None
    full_file.parent.mkdir(parents=True, exist_ok=True)
    full_file.write_text(text, encoding="utf-8")
    head, tail = lines[:-TAIL_LINES], lines[-TAIL_LINES:]
    errors = [line for line in head if ERROR_WORDS.search(line)][:ERROR_LINES]
    kept = "\n".join(tail)[-MAX_CHARS:]
    parts = [f"[Output dài {len(lines)} dòng, {len(text)} ký tự, đã cắt.] Bản đầy đủ: {full_file}"]
    if errors:
        parts += [f"[{len(errors)} dòng lỗi ở phần bị cắt:]", *errors]
    parts += [f"[{len(tail)} dòng cuối:]", kept]
    return "\n".join(parts)
