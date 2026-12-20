"""The IDE workspace API: a project's or a ticket's files, read and edited safely, and what changed."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from minions.domain.work import ProjectAccess

from .test_web import HEADERS, login
from .test_web_team import office_client  # noqa: F401  (fixture re-export)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(folder: Path) -> Path:
    folder.mkdir(parents=True)
    git(folder, "init", "-q", "-b", "main")
    git(folder, "config", "user.email", "t@example.com")
    git(folder, "config", "user.name", "t")
    (folder / "src").mkdir()
    (folder / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8", newline="\n")
    (folder / "README.md").write_text("# demo\n", encoding="utf-8", newline="\n")
    (folder / "node_modules").mkdir()
    (folder / "node_modules" / "x.js").write_text("x", encoding="utf-8", newline="\n")
    (folder / "logo.bin").write_bytes(b"\x89PNG\0\0\0")
    git(folder, "add", "src", "README.md", "logo.bin")
    git(folder, "commit", "-qm", "init")
    return folder


def project(office, c, tmp_path: Path, access: ProjectAccess) -> str:
    repo = make_repo(tmp_path / f"repo-{access.value}")

    async def create() -> str:
        return (await office.projects.create(f"demo {access.value}", path=str(repo), access=access)).id

    return c.portal.call(create)


@pytest.fixture
def ws(office_client, tmp_path):  # noqa: F811
    office, c = office_client
    login(c)
    return office, c, f"project:{project(office, c, tmp_path, ProjectAccess.DIRECT)}"


def test_the_tree_lists_folders_first_and_hides_git_and_dependencies(ws) -> None:
    _office, c, ref = ws
    top = c.get("/api/workspace/tree", params={"ref": ref}).json()
    names = [e["name"] for e in top["entries"]]
    assert names == ["src", "logo.bin", "README.md"] and top["editable"] is True and top["path"] == ""
    inner = c.get("/api/workspace/tree", params={"ref": ref, "path": "src"}).json()
    assert [(e["path"], e["dir"]) for e in inner["entries"]] == [("src/app.py", False)]


def test_a_file_opens_as_text_or_as_binary(ws) -> None:
    _office, c, ref = ws
    f = c.get("/api/workspace/file", params={"ref": ref, "path": "src/app.py"}).json()
    assert f["text"] == "print('hi')\n" and f["binary"] is False and len(f["sha"]) == 64
    b = c.get("/api/workspace/file", params={"ref": ref, "path": "logo.bin"}).json()
    assert b["binary"] is True and b["text"] is None
    assert c.get("/api/workspace/file", params={"ref": ref, "path": "nope.py"}).status_code == 404


@pytest.mark.parametrize("path", ["../outside.txt", "..\\outside.txt", "src/../../outside.txt", ".git/config", "src/.git/x"])
def test_no_path_leaves_the_workspace_or_enters_git(ws, path: str) -> None:
    _office, c, ref = ws
    assert c.get("/api/workspace/file", params={"ref": ref, "path": path}).status_code in (400, 404)
    r = c.put("/api/workspace/file", json={"ref": ref, "path": path, "text": "x", "base_sha": None}, headers=HEADERS)
    assert r.status_code == 400


def test_an_absolute_path_is_refused(ws, tmp_path: Path) -> None:
    _office, c, ref = ws
    outside = tmp_path / "secret.txt"
    outside.write_text("s", encoding="utf-8", newline="\n")
    assert c.get("/api/workspace/file", params={"ref": ref, "path": str(outside)}).status_code in (400, 404)


def test_saving_needs_the_sha_it_was_based_on_and_shows_in_changes(ws) -> None:
    _office, c, ref = ws
    opened = c.get("/api/workspace/file", params={"ref": ref, "path": "src/app.py"}).json()
    saved = c.put("/api/workspace/file", json={"ref": ref, "path": "src/app.py", "text": "print('hello')\n", "base_sha": opened["sha"]}, headers=HEADERS)
    assert saved.status_code == 200 and saved.json()["sha"] != opened["sha"]
    stale = c.put("/api/workspace/file", json={"ref": ref, "path": "src/app.py", "text": "lost", "base_sha": opened["sha"]}, headers=HEADERS)
    assert stale.status_code == 409  # someone (the AI) changed it since: no silent overwrite
    created = c.put("/api/workspace/file", json={"ref": ref, "path": "docs/new.md", "text": "mới", "base_sha": None}, headers=HEADERS)
    assert created.status_code == 200
    again = c.put("/api/workspace/file", json={"ref": ref, "path": "docs/new.md", "text": "x", "base_sha": None}, headers=HEADERS)
    assert again.status_code == 409  # a "new" file that already exists
    changes = c.get("/api/workspace/changes", params={"ref": ref}).json()
    paths = {f["path"]: f for f in changes["files"]}
    assert paths["src/app.py"]["added"] == 1 and paths["docs/new.md"].get("untracked") and "+print('hello')" in changes["diff"]


def test_a_save_needs_the_office_header(ws) -> None:
    _office, c, ref = ws
    r = c.put("/api/workspace/file", json={"ref": ref, "path": "a.txt", "text": "x", "base_sha": None})
    assert r.status_code == 403


def test_a_worktree_project_is_read_only_here(office_client, tmp_path) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    ref = f"project:{project(office, c, tmp_path, ProjectAccess.WORKTREE)}"
    assert c.get("/api/workspace/tree", params={"ref": ref}).json()["editable"] is False
    r = c.put("/api/workspace/file", json={"ref": ref, "path": "a.txt", "text": "x", "base_sha": None}, headers=HEADERS)
    assert r.status_code == 403 and not (tmp_path / "repo-worktree" / "a.txt").exists()


def test_a_bad_ref_is_refused(ws) -> None:
    _office, c, _ref = ws
    assert c.get("/api/workspace/tree", params={"ref": "elsewhere:x"}).status_code == 400
    assert c.get("/api/workspace/tree", params={"ref": "project:prj_missing"}).status_code == 404


def test_a_ticket_worktree_is_editable_and_an_edit_is_noted_for_the_ai_without_waking_it(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    key = c.post("/api/tasks", json={"title": "Sửa lỗi", "template": "code"}, headers=HEADERS).json()["key"]
    folder = office.settings.workspaces_dir / key
    folder.mkdir(parents=True)
    (folder / "a.py").write_bytes(b"x = 1\n")
    ref = f"ticket:{key}"
    assert c.get("/api/workspace/tree", params={"ref": ref}).json()["title"].startswith(key)

    async def counts() -> tuple[int, int]:
        wakes = await office.db.fetchone("SELECT COUNT(*) AS n FROM wake_requests")
        edits = await office.db.fetchall("SELECT body, author_id FROM comments WHERE author_kind = 'edit'")
        return int(wakes["n"]), edits

    wakes_before, _ = c.portal.call(counts)
    sha = c.get("/api/workspace/file", params={"ref": ref, "path": "a.py"}).json()["sha"]
    for text in ("x = 2\n", "x = 3\n"):
        r = c.put("/api/workspace/file", json={"ref": ref, "path": "a.py", "text": text, "base_sha": sha}, headers={**HEADERS, "X-Minions-Name": "Lan"})
        assert r.status_code == 200
        sha = r.json()["sha"]
    wakes_after, edits = c.portal.call(counts)
    assert [(e["author_id"], "a.py" in e["body"]) for e in edits] == [("Lan", True)], "one note per person and file"
    assert wakes_after == wakes_before, "an edit wakes nobody: the note waits for the next run"
    assert (folder / "a.py").read_bytes() == b"x = 3\n"


async def test_an_ai_edit_inside_the_workspace_is_announced_to_open_ides(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from minions.engine.executor import _edit_notifier

    published: list[tuple[str, dict]] = []
    office = SimpleNamespace(bus=SimpleNamespace(publish=lambda name, **data: published.append((name, data))))
    sink = _edit_notifier(office, tmp_path, "ticket:AO-1")
    await sink("tool_use", {"tool": "Edit", "id": "1", "input": {"file_path": str(tmp_path / "src" / "a.py")}})
    await sink("tool_use", {"tool": "Write", "id": "2", "input": {"file_path": str(tmp_path.parent / "elsewhere.py")}})
    await sink("tool_use", {"tool": "Write", "id": "3", "input": {"file_path": "rel/b.md"}})
    await sink("tool_use", {"tool": "Read", "id": "4", "input": {"file_path": str(tmp_path / "c.py")}})
    for call, error in (("1", False), ("2", False), ("3", True), ("4", False)):
        await sink("tool_result", {"id": call, "error": error})
    assert published == [("workspace.changed", {"ref": "ticket:AO-1", "path": "src/a.py", "by": "ai"})], "only a done edit inside the workspace"


def test_search_finds_lines_in_text_files_only_inside_the_workspace(ws) -> None:
    _office, c, ref = ws
    found = c.get("/api/workspace/search", params={"ref": ref, "q": "PRINT"}).json()
    assert [(h["path"], h["line"], h["text"]) for h in found["hits"]] == [("src/app.py", 1, "print('hi')")]
    assert c.get("/api/workspace/search", params={"ref": ref, "q": "x"}).status_code == 400  # too short
    nothing = c.get("/api/workspace/search", params={"ref": ref, "q": "PNG"}).json()
    assert nothing["hits"] == [], "binary files and node_modules are skipped"
