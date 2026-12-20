"""Which files a ticket's code work touches, so two tickets that edit the same file never build at the same time.

An actor works several tickets at once, each in its own worktree; reading and planning never collide, but two
builds on one file would conflict at merge. A ticket's footprint is the files its plan names plus the files its
worktree already changed against main.
"""

from __future__ import annotations

import asyncio
import fnmatch
import re
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from minions.domain.stage import StageTemplate

if TYPE_CHECKING:
    from minions.app import Office
    from minions.domain.work import Ticket

# a relative path with at least one folder and an extension: src/minions/x.py, services/tickets.py:424
_PATH = re.compile(r"(?<![\w/~.:-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,6})(?::\d[\d,-]*)?(?![\w/])")


def edits_code(tpl: StageTemplate, stage_id: str | None) -> bool:
    """A stage that runs code checks writes to the worktree. The stages after it do not: pr only writes the
    pr-description (the office opens the PR, AO-27) and close the dossier, so they never wait for another ticket."""
    stage = next((s for s in tpl.stages if s.id == stage_id), None)
    return stage is not None and any(c.startswith("repo:") or c == "tests_catch_change" for c in stage.checks)


def plan_paths(body: str) -> set[str]:
    return {m.group(1).removeprefix("./") for m in _PATH.finditer(body or "")}


def changed_paths(ws: Path, main: str = "main") -> set[str]:
    """Files the worktree changed against the project's main branch: committed on its branch, staged, modified or new."""
    if not (ws / ".git").exists():
        return set()
    out: set[str] = set()
    for args in (["diff", "--name-only", f"{main}...HEAD"], ["status", "--porcelain", "--untracked-files=all"]):
        try:
            res = subprocess.run(["git", "-C", str(ws), *args], capture_output=True, text=True, encoding="utf-8", timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if res.returncode != 0:
            continue
        for line in res.stdout.splitlines():
            name = line[3:] if args[0] == "status" else line
            name = name.split(" -> ")[-1].strip().strip('"')
            if name:
                out.add(name)
    return out


async def footprint(office: Office, ticket: Ticket) -> set[str]:
    row = await office.db.fetchone("SELECT body FROM documents WHERE ticket_id = ? AND key = 'plan' ORDER BY revision DESC LIMIT 1", (ticket.id,))
    paths = plan_paths(row["body"]) if row else set()
    ws = office.settings.workspaces_dir / ticket.key
    project = await office.projects.get(ticket.project_id) if ticket.project_id else None
    return paths | await asyncio.to_thread(changed_paths, ws, project.main_branch if project else "main")


TEST_DIRS = {"test", "tests", "__tests__", "spec"}
TEST_NAMES = ("test_*", "*_test.*", "*.test.*", "*.spec.*", "*Test.*", "*Tests.*")


def is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return bool(TEST_DIRS & set(parts[:-1])) or any(fnmatch.fnmatchcase(parts[-1], pat) for pat in TEST_NAMES)


def shared(a: set[str], b: set[str]) -> list[str]:
    """Code files both sets name; a partial path (services/x.py) matches the full one (src/minions/services/x.py).
    Test files do not count: each ticket builds on its own branch, and two tickets adding tests to one file is at
    most a merge to settle later, not a reason to hold a build."""
    hits = set()
    for p in a:
        if is_test_path(p):
            continue
        for q in b:
            if p == q or p.endswith("/" + q) or q.endswith("/" + p):
                hits.add(p if len(p) >= len(q) else q)
    return sorted(hits)


# --- line level (two tickets wait only when they edit the same part of a file) ------------------------------------

Ranges = list[tuple[int, int]] | None  # None: the whole file (no line is known)
MARGIN = 25  # lines apart that still count as the same part of a file
BIG_FILE = 400  # a file at least this long, edited at unknown lines, is no reason to wait: edits in it rarely meet
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")
_LINES = re.compile(r"(\d+)(?:-(\d+))?")


def plan_refs(body: str) -> dict[str, Ranges]:
    """The files a plan names, with the lines it names them at (`checks.py:120-140`, `x.py:12,40`); a file named
    only without lines is None."""
    out: dict[str, Ranges] = {}
    for m in _PATH.finditer(body or ""):
        path = m.group(1).removeprefix("./")
        suffix = m.group(0)[len(m.group(1)) :].lstrip(":")
        ranges = [(int(a), int(b or a)) for a, b in _LINES.findall(suffix)] if suffix else []
        if ranges:
            out[path] = (out.get(path) or []) + ranges
        else:
            out.setdefault(path, None)
    return out


def changed_lines(ws: Path, main: str = "main") -> dict[str, Ranges]:
    """The parts of files the worktree changed against main (committed or not), in main's line numbers; a new file is None."""
    if not (ws / ".git").exists():
        return {}
    def git(*args: str) -> str:
        try:
            res = subprocess.run(["git", "-C", str(ws), *args], capture_output=True, text=True, encoding="utf-8", timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return res.stdout if res.returncode == 0 else ""
    base = git("merge-base", main, "HEAD").strip()
    if not base:
        return {}
    out: dict[str, Ranges] = {}
    path = ""
    for line in git("diff", "-U0", "--no-color", base).splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
            if path:
                out.setdefault(path, [])
        elif path and (h := _HUNK.match(line)):
            start, count = int(h.group(1)), int(h.group(2) if h.group(2) is not None else 1)
            ranges = out[path]
            if ranges is not None:
                ranges.append((start, start + max(count, 1) - 1))
    for line in git("status", "--porcelain", "--untracked-files=all").splitlines():
        if line.startswith("??"):
            out[line[3:].strip().strip('"')] = None
    return {k: (v if v else None) for k, v in out.items()}


def _same_file(p: str, q: str) -> bool:
    return p == q or p.endswith("/" + q) or q.endswith("/" + p)


def _meet(a: Ranges, b: Ranges) -> bool:
    return any(x0 - MARGIN <= y1 and y0 - MARGIN <= x1 for x0, x1 in a or [] for y0, y1 in b or [])


def clashing(a: dict[str, Ranges], b: dict[str, Ranges], size: dict[str, int] | None = None) -> list[str]:
    """Code files both tickets edit in the same part. Lines known on both sides: they meet within MARGIN. A side with
    no lines for the file: a clash only for a file shorter than BIG_FILE (`size`, lines; unknown counts as short)."""
    size = size or {}
    hits = set()
    for p, ra in a.items():
        if is_test_path(p):
            continue
        for q, rb in b.items():
            if not _same_file(p, q):
                continue
            name = p if len(p) >= len(q) else q
            if ra is None or rb is None:
                if size.get(name, 0) < BIG_FILE:
                    hits.add(name)
            elif _meet(ra, rb):
                hits.add(name)
    return sorted(hits)


def _tracked(root: Path) -> list[str]:
    try:
        res = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True, encoding="utf-8", timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return res.stdout.splitlines() if res.returncode == 0 else []


def file_lines(root: Path | None, paths: list[str]) -> dict[str, int]:
    """How many lines each file has in the project's checkout (0 when it is not there)."""
    out: dict[str, int] = {}
    tracked: list[str] | None = None
    for p in paths:
        f = (root / p) if root else None
        if f is not None and not f.is_file():  # a plan writes a partial path: web/x.js for src/app/web/x.js
            tracked = _tracked(root) if tracked is None else tracked
            f = next((root / t for t in tracked if t.endswith("/" + p)), None)
        try:
            out[p] = sum(1 for _ in f.open(encoding="utf-8", errors="ignore")) if f and f.is_file() else 0
        except OSError:
            out[p] = 0
    return out


async def footprint_lines(office: Office, ticket: Ticket) -> tuple[dict[str, Ranges], dict[str, int]]:
    """What a ticket edits, by part of file: its plan's references plus its worktree's changes; and the sizes."""
    row = await office.db.fetchone("SELECT body FROM documents WHERE ticket_id = ? AND key = 'plan' ORDER BY revision DESC LIMIT 1", (ticket.id,))
    refs = plan_refs(row["body"]) if row else {}
    project = await office.projects.get(ticket.project_id) if ticket.project_id else None
    ws = office.settings.workspaces_dir / ticket.key
    for path, ranges in (await asyncio.to_thread(changed_lines, ws, project.main_branch if project else "main")).items():
        known = refs.get(path, [])
        refs[path] = None if ranges is None or (path in refs and known is None) else [*(known or []), *ranges]
    root = Path(project.path) if project and project.path else (ws if ws.exists() else None)
    return refs, await asyncio.to_thread(file_lines, root, list(refs))


async def worktree_lines(office: Office, ticket: Ticket) -> tuple[dict[str, Ranges], dict[str, int]]:
    """What a ticket's worktree changed and is not merged yet, by part of file; and the sizes. Not its plan: the
    plan of a merged ticket still names its files, its worktree no longer differs from main (AO-47)."""
    project = await office.projects.get(ticket.project_id) if ticket.project_id else None
    ws = office.settings.workspaces_dir / ticket.key
    refs = await asyncio.to_thread(changed_lines, ws, project.main_branch if project else "main")
    root = Path(project.path) if project and project.path else (ws if ws.exists() else None)
    return refs, await asyncio.to_thread(file_lines, root, list(refs))


FootprintReader = Callable[["Office", "Ticket"], Awaitable[tuple[dict[str, Ranges], dict[str, int]]]]
