"""Indexing again only does what changed (AO-13): the files whose blob changed are parsed again, only the part of the
graph they reach is resolved again, and a source that did not change writes nothing. Every case is checked against
an index built from scratch of the same source."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from mimions.codeintel.index import IndexOptions, index_repo
from mimions.codeintel.store import IndexStore
from mimions.codeintel.sync import FolderSource, Source, local_source

from .seed import IDENT, build_repo, git

SLUG = "gen"


def generated(n: int) -> dict[str, str]:
    """n modules that call each other through imports, a class named after a variable, a base class and a name
    defined once in the repository (`helper`)."""
    files = {
        "gen/__init__.py": "",
        "gen/base.py": "class Base:\n    def ping(self) -> int:\n        return 1\n\n\ndef helper() -> int:\n    return 0\n",
        "gen/net.py": 'import httpx\n\n\ndef send() -> None:\n    httpx.post("https://audit.internal/v1/events")\n',
        "gen/office.py": "def go(office) -> None:\n    office.sources.sync()\n",
        "gen/user.py": "from gen.later import thing\n\n\ndef use() -> int:\n    return thing()\n",
    }
    for i in range(n):
        j, k = (i + 1) % n, (i + 2) % n
        files[f"gen/m{i}.py"] = (
            f"from gen.base import Base\nfrom gen.m{j} import f_{j}\n\n\n"
            f"class Svc{i}(Base):\n    def run_{i}(self) -> int:\n        return f_{i}()\n\n\n"
            f"def f_{i}() -> int:\n    return {i}\n\n\n"
            f"def use_{i}(svc{k}) -> int:\n    return f_{j}() + svc{k}.run_{k}() + helper()\n"
        )
    return files


def edges(store: IndexStore) -> set[tuple[str, str, str, str]]:
    rows = store.all(
        "SELECT s.qualified, d.qualified, e.kind, e.confidence FROM edges e JOIN nodes s ON s.id = e.src JOIN nodes d ON d.id = e.dst "
        "JOIN repos r ON r.id = e.repo_id WHERE r.slug = ?",
        (SLUG,),
    )
    return {tuple(r) for r in rows}  # type: ignore[misc]


def facts(store: IndexStore) -> set[tuple[str, str]]:
    return {(r[0], r[1]) for r in store.all("SELECT kind, name FROM nodes WHERE kind NOT IN ('file', 'symbol')")}


def stats(store: IndexStore) -> dict:
    return json.loads(store.one("SELECT stats_json FROM repos WHERE slug = ?", (SLUG,))[0])  # type: ignore[index]


def same_as_from_scratch(store: IndexStore, source: Source, tmp_path: Path) -> None:
    fresh = IndexStore(tmp_path / f"fresh-{len(list(tmp_path.glob('fresh-*')))}.db")
    try:
        assert index_repo(fresh, SLUG, source).state == "ready"
        assert edges(store) == edges(fresh)
        assert facts(store) == facts(fresh)
    finally:
        fresh.close()
    dangling = store.one("SELECT count(*) FROM edges WHERE dst NOT IN (SELECT id FROM nodes) OR src NOT IN (SELECT id FROM nodes)")
    assert dangling[0] == 0  # type: ignore[index]


def edge_rows(store: IndexStore) -> dict[int, tuple]:
    return {int(r[0]): tuple(r) for r in store.all("SELECT id, file_id, src, dst, kind FROM edges")}


def untouched(store: IndexStore, paths: list[str]) -> dict[int, tuple]:
    """Edges of the files that are not the given ones and have no edge to them: they must keep their row id."""
    marks = ",".join("?" * len(paths))
    files = {int(r[0]) for r in store.all(f"SELECT id FROM files WHERE path IN ({marks})", paths)}
    nodes = {int(r[0]) for r in store.all(f"SELECT id FROM nodes WHERE file_id IN ({','.join('?' * len(files))})", list(files))}
    rows = edge_rows(store)
    pointing = {row[1] for row in rows.values() if row[2] in nodes or row[3] in nodes}
    return {i: row for i, row in rows.items() if row[1] not in files | pointing}


def commit(repo: Path) -> None:
    git(repo, "add", "-A")
    git(repo, *IDENT, "commit", "-q", "-m", "change")


@pytest.fixture
def store(tmp_path: Path) -> IndexStore:
    s = IndexStore(tmp_path / "index.db")
    yield s
    s.close()


def indexed_git(tmp_path: Path, store: IndexStore, n: int) -> Path:
    repo = build_repo(tmp_path / "gen", generated(n))
    assert index_repo(store, SLUG, local_source(repo)).state == "ready"
    return repo


def indexed_folder(tmp_path: Path, store: IndexStore, n: int) -> Path:
    folder = tmp_path / "plain"
    for name, text in generated(n).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    # FolderSource itself: the test folder may sit inside a git worktree, where local_source reads git
    assert index_repo(store, SLUG, FolderSource(folder)).state == "ready"
    return folder


# ---- AC-3: a git repository -----------------------------------------------------------------------------------------


def test_ac3_one_changed_and_one_removed_file_resolve_only_their_part(tmp_path: Path, store: IndexStore) -> None:
    repo = indexed_git(tmp_path, store, 210)
    keep = untouched(store, ["gen/m5.py", "gen/m150.py"])
    (repo / "gen/m5.py").write_text(generated(210)["gen/m5.py"].replace("return 5", "return 55"), encoding="utf-8")
    (repo / "gen/m150.py").unlink()
    commit(repo)

    assert index_repo(store, SLUG, local_source(repo)).state == "ready"
    s = stats(store)
    assert (s["changed"], s["removed"]) == (1, 1)
    assert 0 < s["resolved"] < 20, s  # a few files of 215, not all of them
    after = edge_rows(store)
    assert all(after.get(i) == row for i, row in keep.items())
    same_as_from_scratch(store, local_source(repo), tmp_path)


def _add_same_name(repo: Path) -> None:  # (a) a second `helper`: the unique-name guess changes for every caller
    (repo / "gen/m7.py").write_text(generated(40)["gen/m7.py"] + "\n\ndef helper() -> int:\n    return 7\n", encoding="utf-8")


def _rename_imported(repo: Path) -> None:  # (b) f_3 is imported and called by m2
    (repo / "gen/m3.py").write_text(generated(40)["gen/m3.py"].replace("f_3", "g_3"), encoding="utf-8")


def _remove_imported(repo: Path) -> None:  # (c) m20 is imported by m19
    (repo / "gen/m20.py").unlink()


def _add_prefix_class(repo: Path) -> None:  # (d) office.sources.sync() → SourceService.sync
    (repo / "gen/m30.py").write_text(generated(40)["gen/m30.py"] + "\n\nclass SourceService:\n    def sync(self) -> None:\n        pass\n", encoding="utf-8")


def _change_fact(repo: Path) -> None:  # (e) the old external call loses its last file: its fact node goes
    (repo / "gen/net.py").write_text(generated(40)["gen/net.py"].replace("audit.internal/v1", "audit2.internal/v2"), encoding="utf-8")


def _add_imported_module(repo: Path) -> None:  # (f) gen/later.py, imported by gen/user.py, appears
    (repo / "gen/later.py").write_text("def thing() -> int:\n    return 1\n", encoding="utf-8")


@pytest.mark.parametrize(
    "change", [_add_same_name, _rename_imported, _remove_imported, _add_prefix_class, _change_fact, _add_imported_module],
    ids=["a-same-name", "b-rename-imported", "c-remove-imported", "d-class-prefix", "e-fact", "f-new-module"],
)  # fmt: skip
def test_ac3_dependency_rules_match_a_resolve_from_scratch(tmp_path: Path, store: IndexStore, change: Callable[[Path], None]) -> None:
    repo = indexed_git(tmp_path, store, 40)
    before = facts(store)
    change(repo)
    commit(repo)
    assert index_repo(store, SLUG, local_source(repo)).state == "ready"
    assert stats(store)["errors"] == []
    same_as_from_scratch(store, local_source(repo), tmp_path)
    if change is _change_fact:
        assert facts(store) != before


def test_ac3_a_comment_only_change_keeps_the_edges(tmp_path: Path, store: IndexStore) -> None:
    repo = indexed_git(tmp_path, store, 40)
    before = edges(store)
    (repo / "gen/m9.py").write_text("# a comment\n" + generated(40)["gen/m9.py"], encoding="utf-8")
    commit(repo)
    assert index_repo(store, SLUG, local_source(repo)).state == "ready"
    assert stats(store)["changed"] == 1
    assert edges(store) == before


# ---- AC-4: a folder without git -------------------------------------------------------------------------------------


def _bump(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def test_ac4_a_folder_reads_and_parses_only_the_changed_file(tmp_path: Path, store: IndexStore) -> None:
    folder = indexed_folder(tmp_path, store, 210)
    keep = untouched(store, ["gen/m5.py"])
    target = folder / "gen/m5.py"
    target.write_text(generated(210)["gen/m5.py"].replace("return 5", "return 55"), encoding="utf-8")
    _bump(target)
    source = FolderSource(folder)
    read: list[str] = []
    real = source.read_many

    def spy(files):  # type: ignore[no-untyped-def]
        read.extend(f.path for f in files)
        return real(files)

    source.read_many = spy  # type: ignore[method-assign]
    assert index_repo(store, SLUG, source).state == "ready"
    assert read == ["gen/m5.py"]
    assert stats(store)["changed"] == 1
    after = edge_rows(store)
    assert all(after.get(i) == row for i, row in keep.items())
    same_as_from_scratch(store, FolderSource(folder), tmp_path)


def test_ac4_only_mtime_changed_keeps_the_edges(tmp_path: Path, store: IndexStore) -> None:
    folder = indexed_folder(tmp_path, store, 40)
    before = edges(store)
    _bump(folder / "gen/m3.py")
    assert index_repo(store, SLUG, FolderSource(folder)).state == "ready"
    assert stats(store)["changed"] == 1
    assert edges(store) == before


def test_ac4_a_renamed_file_is_one_removed_and_one_changed(tmp_path: Path, store: IndexStore) -> None:
    folder = indexed_folder(tmp_path, store, 40)
    (folder / "gen/m7.py").rename(folder / "gen/m7b.py")
    assert index_repo(store, SLUG, FolderSource(folder)).state == "ready"
    s = stats(store)
    assert (s["changed"], s["removed"]) == (1, 1)
    same_as_from_scratch(store, FolderSource(folder), tmp_path)


# ---- AC-5: nothing changed, nothing written -------------------------------------------------------------------------


def _snapshot(store: IndexStore) -> tuple:
    row = store.repo(SLUG)
    assert row is not None
    counts = tuple(store.one(f"SELECT count(*) FROM {t}")[0] for t in ("files", "edges", "nodes"))  # type: ignore[index]
    return row["updated_at"], counts


@pytest.mark.parametrize("kind", ["git", "folder"])
def test_ac5_an_unchanged_source_writes_nothing(tmp_path: Path, store: IndexStore, kind: str) -> None:
    path = indexed_git(tmp_path, store, 10) if kind == "git" else indexed_folder(tmp_path, store, 10)
    before, writes = _snapshot(store), store.conn.total_changes
    state = index_repo(store, SLUG, local_source(path) if kind == "git" else FolderSource(path))
    assert state.state == "ready"
    assert store.conn.total_changes == writes
    assert _snapshot(store) == before


def test_ac5_one_changed_file_in_a_folder_is_written(tmp_path: Path, store: IndexStore) -> None:
    folder = indexed_folder(tmp_path, store, 10)
    writes = store.conn.total_changes
    (folder / "gen/m1.py").write_text("# changed\n" + generated(10)["gen/m1.py"], encoding="utf-8")
    _bump(folder / "gen/m1.py")
    assert index_repo(store, SLUG, FolderSource(folder)).state == "ready"
    assert store.conn.total_changes > writes and stats(store)["changed"] == 1


def test_ac5_an_error_state_or_another_level_indexes_again(tmp_path: Path, store: IndexStore) -> None:
    repo = indexed_git(tmp_path, store, 10)
    row = store.repo(SLUG)
    assert row is not None
    store.update_repo(int(row["id"]), state="error", error="boom")
    assert index_repo(store, SLUG, local_source(repo)).state == "ready"
    assert stats(store)["changed"] == 0 and store.repo(SLUG)["error"] is None  # type: ignore[index]
    assert index_repo(store, SLUG, local_source(repo), IndexOptions(level="symbols")).level == "symbols"
    assert stats(store)["changed"] == stats(store)["files"] > 0
