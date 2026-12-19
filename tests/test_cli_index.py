"""`mimions index vacuum`: index.db gives the pages of deleted rows back to the disk, beside a running office (AO-13)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mimions.__main__ import build_parser, cmd_index
from mimions.codeintel.store import IndexStore


def _office(home: Path) -> SimpleNamespace:
    return SimpleNamespace(settings=SimpleNamespace(data_dir=home))


def _filled(home: Path) -> Path:
    """index.db with two repositories' worth of rows, one of them deleted: free pages inside the file."""
    store = IndexStore(home / "index.db")
    for slug in ("gone", "kept"):
        repo_id = store.ensure_repo(slug)
        store.begin()
        for i in range(400):
            store.run("INSERT INTO chunks(text, repo_id, file_id, path, start_line, end_line, symbol) VALUES (?, ?, ?, ?, 1, 9, '')",
                      (f"def f():\n    return {i}\n" * 20, repo_id, i, f"f{i}.py"))  # fmt: skip
        store.commit()
    store.drop_repo("gone")
    store.checkpoint()
    store.close()
    return home / "index.db"


async def _run(home: Path, *argv: str) -> None:
    args = build_parser().parse_args(["--home", str(home), "index", "vacuum", *argv])
    await cmd_index(_office(home), args)  # type: ignore[arg-type]


async def test_ac8_vacuum_shrinks_index_db_and_empties_the_wal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _filled(tmp_path)
    before = path.stat().st_size
    await _run(tmp_path)
    after = path.stat().st_size
    printed = capsys.readouterr().out
    assert after < before
    assert "MB →" in printed and str(path) in printed
    wal = Path(str(path) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    kept = IndexStore(path)
    assert kept.repo("kept") is not None and kept.repo("gone") is None
    kept.close()


async def test_ac8_a_locked_index_fails_fast_with_a_clear_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _filled(tmp_path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # the office in the middle of a pass
    holder.execute("DELETE FROM chunks WHERE rowid = 1")
    try:
        started = time.monotonic()
        with pytest.raises(SystemExit) as exit_:
            await _run(tmp_path, "--busy-timeout", "0.2")
        assert exit_.value.code == 1
        assert time.monotonic() - started < 0.2 + 2
        assert "Không dọn được" in capsys.readouterr().out
    finally:
        holder.execute("ROLLBACK")
        holder.close()


async def test_ac8_no_index_yet_says_so_and_creates_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    await _run(tmp_path)
    assert "Chưa có chỉ mục" in capsys.readouterr().out
    assert not (tmp_path / "index.db").exists()
