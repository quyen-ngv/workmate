"""Code intelligence for the office: which repositories a ticket may see, keeping their index fresh, and reading code
at a commit.

The index lives in <data_dir>/index.db, apart from office.db: it is large and can be rebuilt at any time. Indexing
runs in a worker thread, one repository at a time, so it never blocks a ticket run.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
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

READ_LIMIT_LINES = 400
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


def slug_of(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._/-]+", "-", name.strip()).strip("-").lower() or "repo"


class CodeIntelService:
    def __init__(self, office: Office) -> None:
        self.office = office
        self._store: IndexStore | None = None
        self._lock = asyncio.Lock()  # one indexing pass at a time
        self.options = IndexOptions()

    @property
    def store(self) -> IndexStore:
        if self._store is None:
            self._store = IndexStore(self.office.settings.data_dir / "index.db")
        return self._store

    @property
    def query(self) -> CodeQuery:
        return CodeQuery(self.store)

    def close(self) -> None:
        if self._store is not None:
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
        import logging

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
                logging.getLogger(__name__).exception("index sweep failed")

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
        async with self._lock:
            try:
                try:
                    source = await self.source(repo)
                except (SyncError, ConnectorError, OfficeError) as exc:
                    self.store.ensure_repo(repo.slug, state="error", error=self.office.redact(str(exc))[:300])
                    return state_of(self.store, repo.slug)
                self.office.bus.publish("index.started", repo=repo.slug)
                state = await asyncio.to_thread(
                    index_repo, self.store, repo.slug, source, options or self.options, project_id=repo.project_id, team_id=repo.team_id,
                    root=str(repo.path or ""), default_branch=repo.branch, connection_id=repo.remote.connection if repo.remote else None,
                )  # fmt: skip
                self.office.bus.publish("index.finished" if state.state != "error" else "index.failed", repo=repo.slug, state=state.model_dump())
                return state
            finally:
                await asyncio.to_thread(self.store.checkpoint)  # the WAL of a pass goes back to 0 bytes, done or failed

    async def ensure(self, repos: list[Repo]) -> list[IndexState]:
        """Index what is not indexed yet or is behind its source. A pass that finds nothing changed costs one
        `git rev-parse` and `git ls-tree`."""
        states = []
        for repo in repos:
            row = self.store.repo(repo.slug)
            if row is not None and row["state"] == "ready" and self._lock.locked():
                # another pass holds the lock (a background sweep of a big repo takes minutes): an AI's code tool
                # reads the index it has, a little behind, instead of hanging until that pass ends (AO-13, 19/12)
                states.append(state_of(self.store, repo.slug))
                continue
            head = None
            if row is not None and row["state"] == "ready" and repo.path is not None:
                try:
                    head = await asyncio.to_thread(lambda r=repo: local_source(r.path, r.branch).commit())  # type: ignore[arg-type]
                except SyncError:
                    head = None
            if row is not None and row["state"] == "ready" and head is not None and head == row["indexed_commit"]:
                states.append(state_of(self.store, repo.slug))
            else:
                states.append(await self.index(repo))
        return states

    async def status(self, repos: list[Repo]) -> list[IndexState]:
        return [state_of(self.store, r.slug) for r in repos]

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
