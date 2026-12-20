"""The IDE workspace: browse, read and edit the files of a project or of a ticket's worktree, and see what changed.

A workspace is named by a ref: `project:<id>` (the project's folder; editable only for a project worked on directly)
or `ticket:<KEY>` (the worktree of the ticket's tree, where the AI works: always editable, so a person can take over
and hand it back). Every path stays inside the workspace root (symlinks included) and never enters `.git`. A save
carries the sha of the text it was based on: a file changed meanwhile, by the AI or by someone else, is a conflict.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from minions.app import Office
from minions.domain.work import ProjectAccess

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", ".idea", ".tox"})
MAX_ENTRIES = 1000  # entries listed for one folder
MAX_FILE_BYTES = 1_000_000  # larger files are not opened in the editor
EDIT_KIND = "edit"  # comment kind of a person's edit in a ticket's worktree: shown to the AI's next run, wakes nobody


class SaveBody(BaseModel):
    ref: str
    path: str
    text: str
    base_sha: str | None = None  # None: a new file, which must not exist yet


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def workspace_root(office: Office, ref: str) -> tuple[Path, bool, str, str]:
    """(root folder, editable, base branch for the changes view, title) of a workspace ref."""
    kind, _, ident = ref.partition(":")
    if kind == "project" and ident:
        project = await office.projects.get(ident)
        if not project.path:
            raise HTTPException(404, "Project này không có thư mục")
        return Path(project.path), project.access == ProjectAccess.DIRECT, "HEAD", project.name
    if kind == "ticket" and ident:
        ticket = await office.tickets.get(ident)
        root = await office.tickets.root_of(ticket.id)
        folder = office.settings.workspaces_dir / root.key
        if not folder.is_dir():
            raise HTTPException(404, f"{root.key} chưa có thư mục làm việc")
        project = await office.projects.get(ticket.project_id) if ticket.project_id else None
        return folder, True, project.main_branch if project else "main", f"{root.key} · {root.title}"
    raise HTTPException(400, "ref phải là project:<id> hoặc ticket:<KEY>")


def inside(root: Path, rel: str) -> Path:
    """The path `rel` inside `root`, or 400: no escaping through `..`, an absolute path or a symlink, no `.git`."""
    rel = (rel or "").replace("\\", "/").strip("/")
    if any(part == ".git" for part in rel.split("/")):
        raise HTTPException(400, "Không mở được thư mục .git")
    base = root.resolve()
    target = (base / rel).resolve()
    if target != base and not target.is_relative_to(base):
        raise HTTPException(400, "Đường dẫn nằm ngoài workspace")
    return target


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root.resolve()).as_posix()


def register(app: FastAPI, office: Office) -> None:
    @app.get("/api/workspace/tree")
    async def workspace_tree(ref: str, path: str = "") -> dict[str, Any]:
        root, editable, _base, title = await workspace_root(office, ref)
        folder = inside(root, path)
        if not folder.is_dir():
            raise HTTPException(404, "Không có thư mục này")
        entries = []
        for item in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if item.is_dir() and item.name in SKIP_DIRS:
                continue
            try:
                resolved = item.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(root.resolve()):
                continue  # a symlink pointing outside the workspace is not shown
            entries.append({"name": item.name, "path": _rel(root, resolved), "dir": item.is_dir(), "size": 0 if item.is_dir() else item.stat().st_size})
            if len(entries) >= MAX_ENTRIES:
                break
        return {"ref": ref, "title": title, "path": _rel(root, folder) if folder != root.resolve() else "", "editable": editable, "entries": entries, "truncated": len(entries) >= MAX_ENTRIES}

    @app.get("/api/workspace/file")
    async def workspace_file(ref: str, path: str) -> dict[str, Any]:
        root, editable, _base, _title = await workspace_root(office, ref)
        target = inside(root, path)
        if not target.is_file():
            raise HTTPException(404, "Không có file này")
        size = target.stat().st_size
        out: dict[str, Any] = {"ref": ref, "path": _rel(root, target), "size": size, "editable": editable, "text": None, "binary": False, "too_big": False}
        if size > MAX_FILE_BYTES:
            out["too_big"] = True
            return out
        data = target.read_bytes()
        out["sha"] = sha_of(data)
        if b"\0" in data[:8000]:
            out["binary"] = True
            return out
        try:
            out["text"] = data.decode("utf-8")
        except UnicodeDecodeError:
            out["binary"] = True
        return out

    async def note_edit(ref: str, path: str, request: Request) -> None:
        """A person edited a ticket's worktree: the AI's next run must not work from what it remembers of the file.
        One note per person and file; it reaches the next prompt with the other new comments (engine/executor.py)."""
        kind, _, key = ref.partition(":")
        if kind != "ticket":
            return
        from minions.web.team_api import acting_user

        who = await office.teams.name_of(await acting_user(request, office))
        ticket = await office.tickets.root_of((await office.tickets.get(key)).id)
        body = f"✏️ {who} sửa {path} trong IDE (đọc lại file trước khi sửa tiếp)"
        recent = await office.tickets.comments_after(ticket.id, EDIT_KIND, 0)
        if not any(c.body == body for c in recent[-20:]):
            await office.tickets.add_comment(ticket.id, body, author_kind=EDIT_KIND, author_id=who)

    @app.put("/api/workspace/file")
    async def workspace_save(body: SaveBody, request: Request) -> dict[str, Any]:
        root, editable, _base, _title = await workspace_root(office, body.ref)
        if not editable:
            raise HTTPException(403, "Workspace này chỉ đọc: sửa trong worktree của một ticket")
        target = inside(root, body.path)
        if target == root.resolve() or target.is_dir():
            raise HTTPException(400, "Cần đường dẫn của một file")
        current = sha_of(target.read_bytes()) if target.is_file() else None
        if current != body.base_sha:
            raise HTTPException(409, "File đã thay đổi từ lúc bạn mở (AI hoặc người khác vừa sửa): mở lại rồi sửa tiếp")
        data = body.text.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "File quá lớn để lưu từ trình soạn thảo")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        office.bus.publish("workspace.changed", ref=body.ref, path=_rel(root, target))
        await note_edit(body.ref, _rel(root, target), request)
        return {"ref": body.ref, "path": _rel(root, target), "sha": sha_of(data), "size": len(data)}

    @app.get("/api/workspace/search")
    async def workspace_search(ref: str, q: str) -> dict[str, Any]:
        """Lines containing `q` (case ignored) in the workspace's text files, the way the tree shows them."""
        import asyncio

        root, _editable, _base, _title = await workspace_root(office, ref)
        needle = q.strip().lower()
        if len(needle) < 2:
            raise HTTPException(400, "Cần ít nhất 2 ký tự")
        return await asyncio.to_thread(_search, root.resolve(), needle)

    @app.get("/api/workspace/changes")
    async def workspace_changes(ref: str) -> dict[str, Any]:
        from minions.engine.workspace import changes

        root, _editable, base, _title = await workspace_root(office, ref)
        return await changes(root, base)


MAX_HITS = 200


def _search(base: Path, needle: str) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    files = 0
    for folder, dirs, names in base.walk():
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and (folder / d).resolve().is_relative_to(base))
        for name in sorted(names):
            path = folder / name
            try:
                if not path.resolve().is_relative_to(base) or path.stat().st_size > MAX_FILE_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8000]:
                continue
            files += 1
            for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if needle in line.lower():
                    hits.append({"path": path.relative_to(base).as_posix(), "line": number, "text": line.strip()[:200]})
                    if len(hits) >= MAX_HITS:
                        return {"hits": hits, "files": files, "truncated": True}
    return {"hits": hits, "files": files, "truncated": False}
