"""Looking after ticket worktrees (AO-30): what happens once when a worktree is made (the notes of how it was cut, the
project's `setup` commands) and the removal of the worktrees of tickets closed long ago."""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from minions.domain.errors import NotFound
from minions.domain.work import S
from minions.engine.workspace import Workspace, drop_worktree, ticket_env, without_office_venv, worktree_git_dir

from .checks import MAIN_RERUN_PREFIX, MUTANT_PREFIX, command_list, run_argv

if TYPE_CHECKING:
    from minions.app import Office

log = logging.getLogger(__name__)

SETUP_TIMEOUT_S = 900
SETUP_TAIL = 1500  # characters of a setup command's output shown in the ticket's activity
SWEEP_EVERY_S = 6 * 3600


class WorkspaceCare:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def ready(self, ticket: Any, project: Any, ws: Workspace) -> None:
        """Called once, right after the worktree of a ticket was made: tell people how it was cut, then run the
        project's `setup` commands (install dependencies, warm caches). A failing setup does not stop the ticket: the
        AI sees the output in the ticket and the checks still judge the work."""
        tickets = self.office.tickets
        for note in ws.notes:
            await tickets.add_comment(ticket.id, note, author_kind="system", author_id=None)
        if not ws.created or project is None:
            return
        import os

        env = {**os.environ, **without_office_venv(), **ticket_env(ticket, project)}
        for argv in command_list(project.profile or {}, "setup"):
            code, out, seconds = await run_argv(argv, ws.path, timeout=SETUP_TIMEOUT_S, env=env)
            mark = "✅" if code == 0 else "⚠️"
            tail = out.strip()[-SETUP_TAIL:]
            text = f"{mark} Chuẩn bị workspace: `{' '.join(argv)}` ({seconds:.0f}s, mã thoát {code})"
            await tickets.add_comment(ticket.id, f"{text}\n```\n{tail}\n```" if tail else text, author_kind="system", author_id=None)
            if code != 0:
                break

    async def sweep(self, days: float, *, dry_run: bool = False) -> list[str]:
        """Remove the worktrees of tickets done or cancelled more than `days` ago. The branch stays. A worktree with
        uncommitted changes is kept and reported. Returns one line per worktree looked at and acted on."""
        root = self.office.settings.workspaces_dir
        if days <= 0 or not root.is_dir():
            return []
        limit = datetime.now(UTC) - timedelta(days=days)
        lines: list[str] = []
        for path in sorted(p for p in root.iterdir() if p.is_dir() and (p / ".git").exists()):
            try:
                ticket = await self.office.tickets.get(path.name)
            except NotFound:
                continue
            if ticket.status not in (S.DONE, S.CANCELLED) or _when(ticket.updated_at) > limit:
                continue
            code, dirty, _ = await run_argv(["git", "status", "--porcelain"], path, timeout=60)
            if code != 0 or dirty.strip():
                lines.append(f"{ticket.key}: giữ lại, worktree còn thay đổi chưa commit ({path})")
                continue
            if dry_run:
                lines.append(f"{ticket.key}: sẽ xoá {path}")
                continue
            project = await self.office.projects.get(ticket.project_id) if ticket.project_id else None
            repo = Path(project.path) if project and project.path else None
            if repo is not None:
                await run_argv(["git", "-C", str(repo), "worktree", "remove", "--force", str(path)], repo, timeout=120)
            if path.exists():
                await asyncio.to_thread(shutil.rmtree, path, True)
                if repo is not None:
                    await run_argv(["git", "-C", str(repo), "worktree", "prune"], repo, timeout=60)
            lines.append(f"{ticket.key}: {'đã xoá' if not path.exists() else 'không xoá được'} {path}")
        return lines

    async def drop_leftovers(self) -> list[str]:
        """Remove the scratch worktrees of mutant runs (AO-19) and of repo:test's runs on main (AO-58) an office stopped
        in the middle of. Returns the paths."""
        root = self.office.settings.workspaces_dir
        if not root.is_dir():
            return []
        dropped: list[str] = []
        for path in sorted(p for p in root.iterdir() if p.is_dir() and p.name.startswith((MUTANT_PREFIX, MAIN_RERUN_PREFIX))):
            git_dir = worktree_git_dir(path)
            if git_dir is not None:
                await drop_worktree(git_dir, path)
            elif path.exists():
                await asyncio.to_thread(shutil.rmtree, path, True)
            dropped.append(str(path))
        return dropped

    async def run_forever(self) -> None:
        try:
            for path in await self.drop_leftovers():
                log.info("removed a leftover mutant worktree: %s", path)
        except Exception:
            log.exception("removing leftover mutant worktrees failed")
        while True:
            try:
                for line in await self.sweep(self.office.settings.workspace_keep_days):
                    log.info("workspace sweep: %s", line)
            except Exception:
                log.exception("workspace sweep failed")
            await asyncio.sleep(SWEEP_EVERY_S)


def _when(stamp: str) -> datetime:
    value = datetime.fromisoformat(stamp)
    return value if value.tzinfo else value.replace(tzinfo=UTC)
