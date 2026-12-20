"""Code intelligence for the office: which repositories a ticket may see, keeping their index fresh, and reading code
at a commit.

The index lives in <data_dir>/index.db, apart from office.db: it is large and can be rebuilt at any time. Indexing
runs in a worker thread, one repository at a time, so it never blocks a ticket run.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mimions.codeintel import services as service_map
from mimions.codeintel.index import IndexOptions, index_repo, state_of
from mimions.codeintel.query import CodeQuery
from mimions.codeintel.store import IndexStore
from mimions.codeintel.sync import ApiSource, Source, SyncError, local_source, mirror
from mimions.core.http import git_tls_config
from mimions.domain.errors import NotFound, OfficeError
from mimions.domain.work import Project, Ticket
from mimions.ports.code import RepoRef
from mimions.ports.connection import ConnectorError
from mimions.ports.intel import IndexState, Subgraph, cite

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)

READ_LIMIT_LINES = 400
HEAD_WAIT_S = 2.0
READ_LIMIT_BYTES = 256 * 1024


class CodeIntelError(OfficeError):
    code = 400


@dataclass(frozen=True)
class Repo:
    slug: str
    project_id: str | None
    team_id: str | None
    path: Path | None  # a local folder
    branch: str
    remote: RepoRef | None = None  # a repository on a code host (mirrored into <data_dir>/repos/)


def _left(deadline: float | None) -> float | None:
    """Seconds until `deadline` (never below 0); None: no deadline."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def slug_of(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._/-]+", "-", name.strip()).strip("-").lower() or "repo"


class CodeIntelService:
    def __init__(self, office: Office) -> None:
        self.office = office
        self._store: IndexStore | None = None
        self._reader: IndexStore | None = None
        self._lock = asyncio.Lock()  # one indexing pass at a time; fair: a waiting tool goes before the sweep's next repo
        self._passes = 0  # passes running or waiting for the lock (the lock alone says free while a waiter is next)
        self._pending: set[str] = set()  # repos read as they are while a background pass waits to bring them up to date
        self._tasks: dict[str, asyncio.Task[IndexState | None]] = {}  # the pass of each repository, waited for or not
        self._stop = threading.Event()  # the office shuts down: a pass in its worker thread ends before its next file
        self.options = IndexOptions()

    @property
    def store(self) -> IndexStore:
        """The connection passes write with (in a worker thread)."""
        if self._store is None:
            self._store = IndexStore(self.office.settings.data_dir / "index.db")
        return self._store

    @property
    def reader(self) -> IndexStore:
        """A connection of its own for the tools: in WAL mode it reads what is committed, never the half-written
        transaction of a running pass, and a long statement of that pass (DELETE, VACUUM) does not hold it."""
        if self._reader is None:
            path = self.store.path
            self._reader = IndexStore(path) if path != ":memory:" else self.store
        return self._reader

    @property
    def query(self) -> CodeQuery:
        return CodeQuery(self.reader)

    @property
    def busy(self) -> bool:
        return self._lock.locked() or self._passes > 0

    def stop(self) -> None:
        """The office shuts down: a running pass stops before its next file, and the statement it runs now is cut."""
        self._stop.set()
        if self._store is not None:
            self._store.conn.interrupt()

    def close(self) -> None:
        if self._reader is not None and self._reader is not self._store:
            self._reader.close()
        self._reader = None
        if self._store is not None and not self.busy:  # a stopped pass may still be on it in its thread
            self._store.close()
            self._store = None

    # ---- which repositories ----------------------------------------------------------------------------------

    def _repo_of(self, project: Project) -> Repo | None:
        if project.kind not in ("code", "reference"):
            return None
        if not project.path:
            if not (project.code_connection and project.repo_url):
                return None
            # no folder on this machine: the repository on the project's code host, mirrored or read through the API
            remote = RepoRef(connection=project.code_connection, slug=project.repo_url, default_branch=project.main_branch)
            return Repo(slug_of(f"{project.code_connection}/{project.repo_url}"), project.id, project.team_id, None, project.main_branch, remote)
        path = Path(project.path)
        if not path.is_dir():
            return None
        return Repo(slug_of(project.name), project.id, project.team_id, path, project.main_branch)

    async def repos(self, *, team_id: str | None = None, project_id: str | None = None) -> list[Repo]:
        """Repositories in scope: one project, or every code project of a team (projects without a team belong to
        everyone). A team never sees another team's code."""
        found: list[Repo] = []
        for project in await self.office.projects.list():
            if project_id is not None and project.id != project_id:
                continue
            if project_id is None and project.team_id is not None and project.team_id != team_id:
                continue
            repo = self._repo_of(project)
            if repo is not None:
                found.append(repo)
        return found

    async def for_ticket(self, ticket: Ticket | None) -> list[Repo]:
        """What a ticket may read: its project first, then the other repositories of its team."""
        if ticket is None:
            return await self.repos()
        team = await self.repos(team_id=ticket.team_id)
        own = [r for r in team if r.project_id == ticket.project_id]
        if not own and ticket.project_id:
            own = await self.repos(project_id=ticket.project_id)
        return own + [r for r in team if r not in own]

    async def all_repos(self) -> list[Repo]:
        """Every repository the office keeps an index of: the code projects of every team."""
        return [repo for project in await self.office.projects.list() if (repo := self._repo_of(project)) is not None]

    async def sweep(self) -> list[IndexState]:
        """Bring every index up to its main branch. What did not change costs one `git rev-parse` per repository."""
        return await self.ensure(await self.all_repos())

    async def run_forever(self, every_s: float) -> None:
        """Indexing in the background, behind ticket runs: a pass is put off while a run is active, three times at
        most, so a busy office still gets a fresh index."""
        waited = 0
        while True:
            await asyncio.sleep(every_s)
            if self.office.scheduler.running and waited < 3:
                waited += 1
                continue
            waited = 0
            try:
                await self.sweep()
            except Exception:  # a pass that breaks must not stop the next one
                log.exception("index sweep failed")

    # ---- sources ---------------------------------------------------------------------------------------------

    async def source(self, repo: Repo) -> Source:
        if repo.path is not None:
            return await asyncio.to_thread(local_source, repo.path, repo.branch)
        assert repo.remote is not None
        host = await self.office.connections.adapter(repo.remote.connection)
        auth = None if repo.remote.connection in self.office.settings.code_api_connections else await host.clone_auth(repo.remote)
        if auth is None:  # cloning is not allowed (by the unit or by the host): read through the API, main branch only
            loop = asyncio.get_running_loop()
            return ApiSource(host, repo.remote, lambda coro: asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=300), repo.branch)
        self.office.redact.register(auth.password)
        self.office.redact.register(auth.bearer)
        dest = self.office.settings.data_dir / "repos" / repo.remote.connection / f"{repo.remote.slug}.git"
        return await asyncio.to_thread(mirror, auth.url, dest, repo.branch, auth, git_tls_config())

    # ---- indexing --------------------------------------------------------------------------------------------

    async def index(self, repo: Repo, *, options: IndexOptions | None = None) -> IndexState:
        self._passes += 1
        try:
            return await self._index(repo, options)
        finally:
            self._passes -= 1

    async def _index(self, repo: Repo, options: IndexOptions | None) -> IndexState:
        async with self._lock:
            try:
                try:
                    source = await self.source(repo)
                except (SyncError, ConnectorError, OfficeError) as exc:
                    self.store.ensure_repo(repo.slug, state="error", error=self.office.redact(str(exc))[:300])
                    return state_of(self.store, repo.slug)
                self.office.bus.publish("index.started", repo=repo.slug)
                state = await asyncio.to_thread(
                    index_repo, self.store, repo.slug, source, options or self.options, stop=self._stop, project_id=repo.project_id,
                    team_id=repo.team_id, root=str(repo.path or ""), default_branch=repo.branch,
                    connection_id=repo.remote.connection if repo.remote else None,
                )  # fmt: skip
                self.office.bus.publish("index.finished" if state.state != "error" else "index.failed", repo=repo.slug, state=state.model_dump())
                return state
            finally:
                await self._checkpoint()

    async def _checkpoint(self) -> None:
        """The WAL of a pass goes back to 0 bytes, done or failed. Not while the office shuts down: the pass's thread
        may still write on the same connection ("database table is locked", 20/12 10:09)."""
        if self._stop.is_set():
            return
        try:
            await asyncio.to_thread(self.store.checkpoint)
        except sqlite3.OperationalError as exc:  # the next pass checkpoints again
            log.warning("checkpoint of index.db failed: %s", exc)

    async def ensure(self, repos: list[Repo]) -> list[IndexState]:
        """Index what is not indexed yet or is behind its source, one repository after the other, and wait for it. A
        pass that finds nothing changed costs one `git rev-parse` and `git ls-tree`."""
        states = []
        for repo in repos:
            task = await self._pass_for(repo, None)
            # shielded: a caller that is cancelled must not cut a pass whose thread goes on writing
            states.append((await asyncio.shield(task) or self._state(repo.slug)) if task is not None else self._state(repo.slug))
        return states

    async def ensure_within(self, repos: list[Repo], limit_s: float) -> list[IndexState]:
        """`ensure` for an AI's tool: a pass is waited for `limit_s` at most, then the repository is read as it is
        (marked as updating) while the pass goes on in the background. A tool never runs a pass itself (AO-86: 13
        minutes of code_outline behind a repo left 'indexing' by a killed office)."""
        deadline = time.monotonic() + limit_s
        waited = [task for repo in repos if (task := await self._pass_for(repo, deadline)) is not None]
        if waited:
            await asyncio.wait(waited, timeout=_left(deadline))  # never cancels them
        return [self._state(r.slug) for r in repos]

    async def _pass_for(self, repo: Repo, deadline: float | None) -> asyncio.Task[IndexState | None] | None:
        """The pass a repository needs before it is read, or None when its index is read as it is (a pass of its
        own may then be queued behind)."""
        row = self.reader.repo(repo.slug)
        if row is None or row["indexed_commit"] is None or row["state"] not in ("ready", "indexing"):
            return self._refresh_later(repo)  # nothing to read yet
        if repo.slug in self._pending or row["state"] == "indexing":
            # its own pass is queued or running, or was cut short (the office killed mid-pass): read what was
            # committed before it, and bring it up to date behind
            self._refresh_later(repo)
            return None
        head = None
        if repo.path is not None:
            # a plain folder walks every file for its commit: while a pass runs a tool waits for it a little only
            wait = HEAD_WAIT_S if self.busy else _left(deadline)
            try:
                head = await asyncio.wait_for(asyncio.to_thread(lambda r=repo: local_source(r.path, r.branch).commit()), wait)  # type: ignore[arg-type]
            except (SyncError, TimeoutError):
                head = None
        if head is not None and head == row["indexed_commit"]:
            return None
        # another pass holds the lock (a background sweep of a big repo takes minutes): an AI's code tool reads the
        # index it has, a little behind, and the repo is brought up to date behind it (AO-13, 19/12)
        busy = self.busy
        task = self._refresh_later(repo)
        return None if busy else task

    def _refresh_later(self, repo: Repo) -> asyncio.Task[IndexState | None]:
        """One pass per repository at a time, as a task queued on the lock behind the pass that holds it."""
        task = self._tasks.get(repo.slug)
        if task is not None and not task.done():
            return task
        self._pending.add(repo.slug)

        async def run() -> IndexState | None:
            try:
                return await self.index(repo)
            except Exception:  # the next sweep tries again
                log.exception("index of %s failed", repo.slug)
                return None
            finally:
                self._pending.discard(repo.slug)

        task = asyncio.create_task(run(), name=f"index-{repo.slug}")
        self._tasks[repo.slug] = task
        task.add_done_callback(lambda done: self._tasks.pop(repo.slug) if self._tasks.get(repo.slug) is done else None)
        return task

    def _state(self, slug: str) -> IndexState:
        state = state_of(self.reader, slug)
        updating = slug in self._pending or (state.state == "indexing" and state.indexed_commit is not None and self.busy)
        return state.model_copy(update={"updating": True}) if updating else state

    async def status(self, repos: list[Repo]) -> list[IndexState]:
        return [self._state(r.slug) for r in repos]

    async def drop(self, slug: str) -> bool:
        """Forget the index of one repository and give its pages back to the disk (VACUUM), never in the middle of a
        pass. A repository that has no index: False."""

        def work() -> bool:
            if not self.store.drop_repo(slug):
                return False
            self.store.vacuum()
            return True

        async with self._lock:
            return await asyncio.to_thread(work)

    # ---- reading ---------------------------------------------------------------------------------------------

    async def read(self, repo: Repo, path: str, *, lines: tuple[int, int] | None = None, at: str | None = None) -> dict[str, Any]:
        """A piece of a file at a commit, straight from the source (never from the index), with the hash of what was
        returned: the evidence a document pins."""
        clean = path.replace("\\", "/").strip().lstrip("/")
        if ".." in clean.split("/"):
            raise CodeIntelError("đường dẫn không hợp lệ")
        source = await self.source(repo)
        commit = at or await asyncio.to_thread(source.commit)
        try:
            data = await asyncio.to_thread(source.read, clean, at)
        except SyncError as exc:
            raise NotFound(f"không có {clean} trong {repo.slug} ở {commit[:10]}") from exc
        if b"\0" in data[:8192]:
            raise CodeIntelError(f"{clean} là file nhị phân")
        all_lines = data[:READ_LIMIT_BYTES * 8].decode("utf-8", "replace").split("\n")
        total = len(all_lines)
        start, end = lines or (1, total)
        start = max(1, start)
        end = min(total, max(start, end))
        if start > total:
            raise NotFound(f"{clean} chỉ có {total} dòng (hỏi dòng {start})")
        truncated = end - start + 1 > READ_LIMIT_LINES
        end = min(end, start + READ_LIMIT_LINES - 1)
        text = "\n".join(all_lines[start - 1 : end])
        return {
            "repo": repo.slug, "path": clean, "start": start, "end": end, "total_lines": total, "text": text, "commit": commit,
            "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(), "cite": cite(repo.slug, clean, start, end), "truncated": truncated,
        }  # fmt: skip

    async def exists(self, repo: Repo, path: str, *, at: str | None = None) -> bool:
        source = await self.source(repo)
        return await asyncio.to_thread(source.exists, path.replace("\\", "/").strip().lstrip("/"), at)

    # ---- service map -----------------------------------------------------------------------------------------

    async def map(self, repos: list[Repo], *, focus: str | None = None, depth: int = 1, tables: str = "shared") -> Subgraph:
        """The system map: the services of `repos` and how they reach each other."""
        declared = {}
        for repo in repos:
            try:
                source = await self.source(repo)
                text = (await asyncio.to_thread(source.read, service_map.DECLARED_FILE)).decode("utf-8", "replace")
            except (SyncError, OfficeError, ConnectorError):
                text = ""
            declared[repo.slug] = service_map.load_declared(text)
        graph = await asyncio.to_thread(service_map.build_map, self.query, [r.slug for r in repos], declared, tables=tables)
        return service_map.focus(graph, focus, depth) if focus else graph
