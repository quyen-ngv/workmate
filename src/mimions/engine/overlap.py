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
from pathlib import Path
from typing import TYPE_CHECKING

from mimions.domain.stage import StageTemplate

if TYPE_CHECKING:
    from mimions.app import Office
    from mimions.domain.work import Ticket

# a relative path with at least one folder and an extension: src/mimions/x.py, services/tickets.py:424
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
    """Code files both sets name; a partial path (services/x.py) matches the full one (src/mimions/services/x.py).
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
