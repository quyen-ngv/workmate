"""A second Read of a file that has not changed gets a short answer instead of the file (AO-48): its content is already
in the conversation, and every copy is paid again on each later turn. Asked once more, the Read runs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class _Read:
    number: int  # which Read of the run it was
    stamp: tuple[int, int]  # mtime_ns, size of the file then
    answered_short: bool = False


class Rereads:
    """The Reads of one run, by file and part (offset, limit, pages)."""

    def __init__(self) -> None:
        self._reads: dict[tuple[str, Any, Any, Any], _Read] = {}
        self._count = 0

    def short_answer(self, args: dict[str, Any], workspace: Path) -> str | None:
        """The short answer for this Read when it repeats the last one of the same part of an unchanged file, else None
        (the Read runs and is remembered)."""
        self._count += 1
        raw = str(args.get("file_path") or "")
        if not raw:
            return None
        path = Path(raw) if Path(raw).is_absolute() else workspace / raw
        key = (str(path.resolve()), args.get("offset"), args.get("limit"), args.get("pages"))
        try:
            info = path.stat()
        except OSError:  # nothing to remember: the Read reports the missing file itself
            self._reads.pop(key, None)
            return None
        stamp = (info.st_mtime_ns, info.st_size)
        last = self._reads.get(key)
        if last is not None and last.stamp == stamp and not last.answered_short:
            last.answered_short = True
            return (
                f"Đã đọc ở lượt {last.number}, chưa đổi: {raw} (cùng offset/limit). Nội dung vẫn ở phía trên trong cuộc "
                "trò chuyện này. Gọi lại đúng lệnh này lần nữa nếu cần cả nội dung."
            )
        self._reads[key] = _Read(self._count, stamp)
        return None

    def forget(self) -> None:
        """The session compacted its context: the files read before are no longer in it."""
        self._reads.clear()
