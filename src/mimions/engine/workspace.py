"""Where an actor works on a ticket. The project decides:

- worktree:  a git worktree + branch per ticket tree, created from the project's repo;
- direct:    the project folder itself (the scheduler runs one ticket at a time per such project);
- read_only: a scratch folder per ticket tree, with read access to the project folder (if any).
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from mimions.domain.org import Position, WorkspaceKind
from mimions.domain.work import Project, ProjectAccess, Ticket
from mimions.security.shell import TICKET_TMP


@dataclass(frozen=True)
class Workspace:
    path: Path
    kind: WorkspaceKind
    branch: str | None = None
    read_dirs: list[Path] = field(default_factory=list)  # readable, not writable
    direct: bool = False  # editing the user's real folder
    created: bool = False  # the worktree was made by this call (the setup step runs once, then)
    notes: tuple[str, ...] = ()  # what the office has to tell people about how the worktree was made


class WorkspaceError(Exception):
    pass


class WorkspaceManager:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def realize(self, ticket: Ticket, project: Project | None, position: Position, root: Ticket | None = None) -> Workspace:
        project_dir = Path(project.path) if project and project.path else None
        # Workspaces belong to the ticket tree (not the actor) so BA, Lead, DEV and QA see the same files.
        root = root or ticket
        anchor = root.key
        path = (self.root / anchor).resolve()
        if project_dir and project and project.access == ProjectAccess.DIRECT:
            # Drafts written while the project was still read-only stay readable, so nothing is lost.
            drafts = [path] if path.is_dir() and any(path.iterdir()) else []
            return Workspace(project_dir, WorkspaceKind.FOLDER, direct=True, read_dirs=drafts)
        if project_dir and project and project.access == ProjectAccess.WORKTREE:
            drafts = []
            if path.is_dir() and not (path / ".git").exists() and any(path.iterdir()):
                # The tree started read-only (a plain scratch folder); move it aside for the worktree, keep it readable.
                draft = path.with_name(f"{anchor}-draft")
                if not draft.exists():
                    path.rename(draft)
                drafts = [draft]
            elif path.with_name(f"{anchor}-draft").is_dir():
                drafts = [path.with_name(f"{anchor}-draft")]
            branch = branch_name(root)
            created, notes = await self._ensure_worktree(project_dir, path, branch, project.main_branch)
            return Workspace(path, WorkspaceKind.GIT_WORKTREE, branch, read_dirs=drafts, created=created, notes=tuple(notes))
        path.mkdir(parents=True, exist_ok=True)
        return Workspace(path, WorkspaceKind.FOLDER, read_dirs=[project_dir] if project_dir else [])

    async def _ensure_worktree(self, repo: Path, path: Path, branch: str, base: str) -> tuple[bool, list[str]]:
        """(made now, notes). A new branch starts from the newest main branch: the remote's when this machine is behind."""
        if (path / ".git").exists():
            return False, []
        path.parent.mkdir(parents=True, exist_ok=True)
        notes: list[str] = []
        exists = await _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        if exists[0] == 0:
            args = ["worktree", "add", str(path), branch]
        else:
            start, note = await fresh_base(repo, base)
            if note:
                notes.append(note)
            # --no-track: the ticket's branch must never push to the main branch of the remote
            args = ["worktree", "add", "--no-track", "-b", branch, str(path), start]
        code, out = await _git(repo, *args, check=False)
        if code != 0:
            raise WorkspaceError(f"git worktree add failed: {out.strip()}")
        return True, notes


FETCH_TIMEOUT_S = 60


async def fresh_base(repo: Path, base: str, remote: str = "origin") -> tuple[str, str]:
    """(the ref to cut a new worktree from, a note for people). With a remote, fetch the main branch first: when this
    machine's copy is behind, the ticket starts from the remote's. A failed fetch (no network, no login) is a warning
    and the local copy is used. A local branch that is ahead or has diverged is kept: its commits are not on the remote."""
    code, remotes = await _git(repo, "remote", check=False)
    if code != 0 or remote not in remotes.split():
        return base, ""
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(repo), "fetch", "--quiet", remote, base,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), FETCH_TIMEOUT_S)
        failed = "" if proc.returncode == 0 else (out.decode("utf-8", "replace").strip().splitlines() or ["lỗi không rõ"])[-1][:200]
    except TimeoutError:
        proc.kill()
        failed = f"quá {FETCH_TIMEOUT_S} giây"
    if failed:
        return base, f"⚠️ Không fetch được {remote}/{base} ({failed}): worktree cắt từ bản {base} ở máy, có thể đã cũ."
    behind, _ = await _git(repo, "merge-base", "--is-ancestor", base, f"{remote}/{base}", check=False)
    _code, count = await _git(repo, "rev-list", "--count", f"{base}..{remote}/{base}", check=False)
    if behind == 0 and count.strip().isdigit() and int(count.strip()) > 0:
        return f"{remote}/{base}", f"Nhánh {base} ở máy chậm hơn {remote} {count.strip()} commit: worktree cắt từ {remote}/{base}."
    return base, ""


PORT_BASE = 20000
PORTS_PER_TICKET = 10


def without_office_venv(environ: Mapping[str, str] | None = None, prefix: str | None = None, base_prefix: str | None = None) -> dict[str, str]:
    """The office's own Python virtualenv kept out of the AI's commands. Started with `uv run`, the office has it first on
    PATH: a bare `python` / `pytest` in a ticket then runs the office's interpreter and imports the office's installed
    packages, not the code of the worktree (seen when Mimions worked on its own repository). The runtimes add these
    values over the inherited environment, so the folder is dropped from PATH and VIRTUAL_ENV emptied."""
    environ = os.environ if environ is None else environ
    prefix, base_prefix = prefix or sys.prefix, base_prefix or sys.base_prefix
    if Path(prefix) == Path(base_prefix):
        return {}  # not in a virtualenv
    bin_dir = os.path.normcase(str(Path(prefix) / ("Scripts" if os.name == "nt" else "bin")))
    path = os.pathsep.join(p for p in environ.get("PATH", "").split(os.pathsep) if p and os.path.normcase(p.rstrip("\\/")) != bin_dir)
    return {"PATH": path, "VIRTUAL_ENV": ""}


def ticket_env(ticket: Ticket, project: Project | None) -> dict[str, str]:
    """Per-ticket names and ports so parallel tickets never collide: a compose project name and a block of ten
    ports (AO_PORT_0..9, plus the names the project profile asks for, e.g. APP_PORT, DB_PORT)."""
    base = PORT_BASE + (ticket.id % 2000) * PORTS_PER_TICKET
    env = {"COMPOSE_PROJECT_NAME": f"ao-{ticket.key.lower()}", "AO_TICKET": ticket.key, "AO_PORT_BASE": str(base)}
    for i in range(PORTS_PER_TICKET):
        env[f"AO_PORT_{i}"] = str(base + i)
    names = (project.profile.get("ports") if project else None) or []
    for i, name in enumerate(names[:PORTS_PER_TICKET]):
        if re.fullmatch(r"[A-Z][A-Z0-9_]{1,40}", str(name)):
            env[str(name)] = str(base + i)
    return env


async def ticket_tmp(ws: Workspace) -> dict[str, str]:
    """TMPDIR/TEMP/TMP of a run: a temp folder inside the workspace (the policy lets the actor write to $TMPDIR
    without a click, /tmp would ask). In a git checkout (a worktree, or a direct project that may sit in a
    subfolder of its repo) it goes to info/exclude once, so it is never committed. CLAUDE_CODE_TMPDIR too: Claude
    Code puts its own TMPDIR (sandbox) under it."""
    tmp = ws.path / TICKET_TMP
    tmp.mkdir(parents=True, exist_ok=True)
    if ws.kind == WorkspaceKind.GIT_WORKTREE or ws.direct:
        code, out = await _git(ws.path, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude", check=False)
        if code == 0 and out.strip():
            exclude = Path(out.strip())
            lines = exclude.read_text(encoding="utf-8", errors="replace").splitlines() if exclude.is_file() else []
            if f"{TICKET_TMP}/" not in (line.strip() for line in lines):
                exclude.parent.mkdir(parents=True, exist_ok=True)
                prefix = "\n" if lines and not exclude.read_bytes().endswith(b"\n") else ""
                with exclude.open("a", encoding="utf-8") as f:
                    f.write(f"{prefix}{TICKET_TMP}/\n")
    value = str(tmp)
    return {"TMPDIR": value, "TEMP": value, "TMP": value, "CLAUDE_CODE_TMPDIR": value}


async def cleanup_ticket(ticket: Ticket, workspace: Path) -> None:
    """Stop the ticket's compose services (best effort) when its work is over."""
    import shutil

    if shutil.which("docker") is None or not workspace.is_dir():
        return
    proc = await asyncio.create_subprocess_exec(
        "docker", "compose", "-p", f"ao-{ticket.key.lower()}", "down", "-v", "--remove-orphans",
        cwd=str(workspace), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), 120)
    except TimeoutError:
        proc.kill()


async def changes(workspace: Path, base: str) -> dict:
    """What the ticket changed so far (Files / Changes panel): files with +/- counts and the diff. `core.safecrlf=false`:
    git's line-ending warning goes to the same output (`_git` merges stderr) and must not show up as a line of the diff."""
    if not (workspace / ".git").exists():
        return {"git": False, "files": [], "diff": ""}
    code, merge_base = await _git(workspace, "merge-base", "HEAD", base, check=False)
    start = merge_base.strip() if code == 0 and merge_base.strip() else "HEAD"
    _code, branch = await _git(workspace, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    _code, numstat = await _git(workspace, "-c", "core.safecrlf=false", "diff", "--numstat", start, check=False)
    files = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            added, removed, path = parts
            files.append({"path": path, "added": int(added) if added.isdigit() else 0, "removed": int(removed) if removed.isdigit() else 0})
    _code, untracked = await _git(workspace, "ls-files", "--others", "--exclude-standard", check=False)
    for path in untracked.splitlines():
        if path.strip():
            files.append({"path": path.strip(), "added": 0, "removed": 0, "untracked": True})
    _code, diff = await _git(workspace, "-c", "core.safecrlf=false", "diff", "--no-color", start, check=False)
    return {"git": True, "branch": branch.strip(), "base": base, "files": files, "diff": diff[:200_000], "truncated": len(diff) > 200_000}


async def drop_worktree(repo: Path, path: Path) -> None:
    """Remove a scratch worktree of `repo` (a merge, a mutant run) and forget it in git; nothing to do when it is gone.
    `repo` may be any worktree of the repository or its git folder."""
    import shutil

    if path.exists():
        await _git(repo, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():
        await asyncio.to_thread(shutil.rmtree, path, True)
    await _git(repo, "worktree", "prune", check=False)


def worktree_git_dir(path: Path) -> Path | None:
    """The git folder of the repository a linked worktree belongs to, read from its `.git` file
    ("gitdir: <repo>/.git/worktrees/<name>"); None when `path` is not a linked worktree."""
    try:
        text = (path / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    own = Path(text.removeprefix("gitdir:").strip())
    return own.parent.parent if own.parent.name == "worktrees" else None


def branch_name(root: Ticket) -> str:
    return f"t/{root.key.lower()}-{_slug(root.title)}"


def _slug(text: str, limit: int = 24) -> str:
    ascii_text = unicodedata.normalize("NFD", text.lower().replace("đ", "d")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug[:limit].rstrip("-") or "work"


async def _git(repo: Path, *args: str, check: bool = True) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(repo), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    text = out.decode("utf-8", "replace")
    if check and proc.returncode != 0:
        raise WorkspaceError(text)
    return proc.returncode or 0, text
