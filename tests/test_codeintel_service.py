"""The office side of code intelligence: the background indexing loop, a code tool never waiting behind another
repository's pass (AO-13), the order of passes, and the upkeep of index.db (checkpoint, VACUUM)."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import minions.services.codeintel as codeintel_mod
from minions.codeintel.index import index_repo, state_of
from minions.codeintel.query import CodeQuery
from minions.codeintel.store import IndexStore
from minions.codeintel.sync import SyncError, local_source
from minions.ports.intel import IndexState
from minions.services.codeintel import CodeIntelService, Repo
from minions.tools import code_tools

from .seed import IDENT, build_repo, git
from .test_codeintel_partial import generated


async def passes(running: dict[str, str], sweeps_wanted: int) -> int:
    """Run the loop until `sweeps_wanted` passes were made; returns how many times it slept before that."""
    service = CodeIntelService(SimpleNamespace(scheduler=SimpleNamespace(running=running)))  # type: ignore[arg-type]
    done = asyncio.Event()
    count = {"sweeps": 0, "sleeps": 0, "slept": 0}

    async def sweep() -> list:
        count["sweeps"] += 1
        if count["sweeps"] == sweeps_wanted:
            count["slept"] = count["sleeps"]
            done.set()
        return []

    real_sleep = asyncio.sleep

    async def sleep(_: float) -> None:
        count["sleeps"] += 1
        await real_sleep(0)

    service.sweep = sweep  # type: ignore[method-assign]
    asyncio.sleep = sleep  # type: ignore[assignment]
    try:
        task = asyncio.create_task(service.run_forever(0))
        await asyncio.wait_for(done.wait(), timeout=5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    finally:
        asyncio.sleep = real_sleep  # type: ignore[assignment]
    return count["slept"]


async def test_index_loop_sweeps_when_the_office_is_idle() -> None:
    assert await passes({}, sweeps_wanted=2) == 2


async def test_index_loop_puts_a_pass_off_three_times_at_most_while_a_run_is_active() -> None:
    assert await passes({"actor": "run-1"}, sweeps_wanted=1) == 4


async def test_a_ready_index_is_read_while_another_pass_holds_the_lock() -> None:
    """AO-13 (19/12): after a restart the sweep reindexed a 27k-file repo for 8 minutes and code_outline on another
    repo hung behind the lock. A repo with a ready index is read as it is; one never indexed still waits."""
    from pathlib import Path

    service = CodeIntelService(SimpleNamespace())  # type: ignore[arg-type]
    rows = {"ready": {"state": "ready", "indexed_commit": "old"}, "new": None}
    service._store = service._reader = SimpleNamespace(repo=lambda slug: rows[slug])  # type: ignore[assignment]
    indexed: list[str] = []

    async def index(repo, **_kw):
        indexed.append(repo.slug)
        return repo.slug

    service.index = index  # type: ignore[method-assign]
    import minions.services.codeintel as mod

    real_state = mod.state_of
    mod.state_of = lambda _store, slug: IndexState(repo=f"state:{slug}")  # type: ignore[assignment]
    try:
        ready = SimpleNamespace(slug="ready", path=Path("."), branch="main")
        new = SimpleNamespace(slug="new", path=Path("."), branch="main")
        async with service._lock:  # a sweep is indexing some other repo
            got = await asyncio.wait_for(service.ensure([ready]), timeout=3)
            assert [s.repo for s in got] == ["state:ready"] and indexed == []
            assert await service.ensure([new]) == ["new"]  # not indexed yet: indexes (waits for the lock in real life)
    finally:
        mod.state_of = real_state  # type: ignore[assignment]


# ---- a code tool beside another repository's pass (AO-13) ----------------------------------------------------------


def service_in(home: Path) -> CodeIntelService:
    office = SimpleNamespace(
        settings=SimpleNamespace(data_dir=home), bus=SimpleNamespace(publish=lambda *_a, **_k: None), redact=lambda text: text,
        scheduler=SimpleNamespace(running={}),
    )  # fmt: skip
    return CodeIntelService(office)  # type: ignore[arg-type]


def git_repo(tmp_path: Path, slug: str, n: int = 10) -> Repo:
    return Repo(slug, None, None, build_repo(tmp_path / slug, generated(n)), "main")


def add_function(repo: Repo) -> None:
    assert repo.path is not None
    target = repo.path / "gen/m1.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n\ndef added() -> int:\n    return 1\n", encoding="utf-8")
    git(repo.path, "add", "-A")
    git(repo.path, *IDENT, "commit", "-q", "-m", "add")


def tool_ctx(service: CodeIntelService, repos: list[Repo]) -> Any:
    async def for_ticket(_ticket: Any) -> list[Repo]:
        return repos

    service.for_ticket = for_ticket  # type: ignore[method-assign]
    return SimpleNamespace(office=SimpleNamespace(codeintel=service, tickets=None), ticket_id=None)


async def hold_lock(service: CodeIntelService, held: asyncio.Event, release: asyncio.Event) -> None:
    """Another repository's pass (a sweep of a 27k-file folder took 8 minutes): it holds the lock until released."""
    async with service._lock:
        held.set()
        await release.wait()


async def wait_until(check: Any, timeout: float = 15) -> None:
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.05)


def wal_bytes(service: CodeIntelService) -> int:
    wal = Path(service.store.path + "-wal")
    return wal.stat().st_size if wal.exists() else 0


async def test_ac1_a_ready_repo_answers_from_its_index_while_another_pass_holds_the_lock(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    await service.index(a)
    old = str(service.store.repo("a")["indexed_commit"])  # type: ignore[index]
    add_function(a)
    held, release = asyncio.Event(), asyncio.Event()
    other = asyncio.create_task(hold_lock(service, held, release))
    await held.wait()
    ctx = tool_ctx(service, [a])
    try:
        started = time.monotonic()
        text = await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)
        assert time.monotonic() - started <= 5
        assert f"⚠ a: chỉ mục ở commit {old[:10]}, đang cập nhật" in text
        assert "added" not in text  # the index it has
        found = await asyncio.wait_for(code_tools.code_search({"query": "f_1"}, ctx), timeout=5)
        assert "đang cập nhật" in found
    finally:
        release.set()
        await other
    await wait_until(lambda: not service._pending)  # brought up to date without another tool call
    assert service.store.repo("a")["indexed_commit"] == git(a.path, "rev-parse", "HEAD")  # type: ignore[arg-type,index]
    text = await code_tools.code_outline({"path": "gen/m1.py"}, ctx)
    assert "added" in text and "đang cập nhật" not in text


async def test_ac1_a_stale_repo_with_the_lock_free_is_indexed_before_the_answer(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    await service.index(a)
    add_function(a)
    text = await code_tools.code_outline({"path": "gen/m1.py"}, tool_ctx(service, [a]))
    assert "added" in text and "đang cập nhật" not in text
    assert not service._tasks


async def test_ac1_three_calls_queue_one_background_pass(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    await service.index(a)
    add_function(a)
    calls: list[str] = []
    real = service.index

    async def counting(repo: Repo, **kw: Any) -> IndexState:
        calls.append(repo.slug)
        return await real(repo, **kw)

    service.index = counting  # type: ignore[method-assign]
    held, release = asyncio.Event(), asyncio.Event()
    other = asyncio.create_task(hold_lock(service, held, release))
    await held.wait()
    ctx = tool_ctx(service, [a])
    for _ in range(3):
        await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)
    assert len(service._tasks) == 1 and service._pending == {"a"}
    release.set()
    await other
    await wait_until(lambda: not service._pending)
    assert calls == ["a"]
    assert [s.updating for s in await service.status([a])] == [False]


def slow_passes(service: CodeIntelService, delays: dict[str, float]) -> dict[str, threading.Event]:
    """Real passes, slowed down inside their write transaction: after each file is written the worker thread
    sleeps `delays[slug]`. The returned events say a repo's write transaction is open."""
    in_tx = {slug: threading.Event() for slug in delays}
    real = service.source

    async def source(repo: Repo) -> Any:
        src = await real(repo)
        read = src.read_many

        def read_many(files: Any) -> Any:
            for item in read(files):
                yield item
                in_tx[repo.slug].set()
                time.sleep(delays[repo.slug])

        src.read_many = read_many  # type: ignore[method-assign]
        return src

    service.source = source  # type: ignore[method-assign]
    return in_tx


async def test_ac12_ac1_code_outline_answers_while_a_real_pass_of_a_big_repo_writes_the_db(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a, big = git_repo(tmp_path, "a"), git_repo(tmp_path, "big", 300)
    await service.index(a)
    add_function(a)
    in_tx = slow_passes(service, {"big": 0.02, "a": 3.0})
    sweep = asyncio.create_task(service.index(big))  # ~6 s with its write transaction open
    await wait_until(in_tx["big"].is_set)
    ctx = tool_ctx(service, [a])
    started = time.monotonic()
    text = await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)
    assert time.monotonic() - started <= 5 and not sweep.done()
    assert "đang cập nhật" in text and "f_1" in text
    await asyncio.wait_for(sweep, timeout=60)
    # A's own background pass: what it has written but not committed yet is never read
    await wait_until(in_tx["a"].is_set)
    text = await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)
    assert "f_1" in text and "added" not in text and "đang cập nhật" in text
    await wait_until(lambda: not service._pending, timeout=30)
    text = await code_tools.code_outline({"path": "gen/m1.py"}, ctx)
    assert "added" in text and "đang cập nhật" not in text


async def test_ac1_a_pass_waiting_for_the_lock_counts_as_busy(tmp_path: Path) -> None:
    """The lock says free between one pass and the waiter it woke: a tool must not queue behind that waiter."""
    service = service_in(tmp_path)
    a, other = git_repo(tmp_path, "a"), git_repo(tmp_path, "other")
    await service.index(a)
    add_function(a)
    await service._lock.acquire()
    queued = asyncio.create_task(service.index(other))
    await asyncio.sleep(0.05)
    service._lock.release()
    assert not service._lock.locked() and service.busy
    states = await asyncio.wait_for(service.ensure([a]), timeout=5)
    assert states[0].updating is True
    await queued
    await wait_until(lambda: not service._pending)


@pytest.fixture
def fake_passes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[CodeIntelService, list[str], dict[str, threading.Event]]:
    """A service whose passes only record their order; the repo in `gates` waits for its gate (a long pass)."""
    service = service_in(tmp_path)
    order: list[str] = []
    gates: dict[str, threading.Event] = {}

    def fake_index_repo(store: Any, slug: str, _source: Any, _options: Any, **_fields: Any) -> IndexState:
        order.append(slug)
        if slug in gates:
            assert gates[slug].wait(10)
        store.ensure_repo(slug, state="ready", indexed_commit="c1", head_commit="c1")
        return state_of(store, slug)

    async def source(repo: Repo) -> Any:
        if repo.slug == "broken":
            raise SyncError("git rev-parse: not a repository")
        return None

    monkeypatch.setattr(codeintel_mod, "index_repo", fake_index_repo)
    service.source = source  # type: ignore[method-assign]
    return service, order, gates


def remote(slug: str) -> Repo:
    return Repo(slug, None, None, None, "main")


async def test_ac2_a_repo_never_indexed_goes_right_after_the_running_pass(fake_passes: Any) -> None:
    service, order, gates = fake_passes
    gates.update(b=threading.Event(), c=threading.Event())
    sweep = asyncio.create_task(service.ensure([remote("b"), remote("c")]))
    await wait_until(lambda: order == ["b"])
    tool = asyncio.create_task(service.ensure([remote("a")]))
    await asyncio.sleep(0.2)  # the tool waits on the lock behind B
    gates["b"].set()
    states = await asyncio.wait_for(tool, timeout=5)
    assert [(s.repo, s.state) for s in states] == [("a", "ready")]
    assert order[:2] == ["b", "a"] and not sweep.done()  # the tool answered before C was done
    gates["c"].set()
    await asyncio.wait_for(sweep, timeout=5)
    assert order == ["b", "a", "c"]


async def test_ac2_a_repo_never_indexed_with_the_lock_free_is_indexed_at_once(fake_passes: Any) -> None:
    service, order, _ = fake_passes
    states = await asyncio.wait_for(service.ensure([remote("a")]), timeout=5)
    assert order == ["a"] and states[0].state == "ready"


async def test_ac2_a_broken_source_is_an_error_and_the_sweep_goes_on(fake_passes: Any) -> None:
    service, order, _ = fake_passes
    states = await service.ensure([remote("broken"), remote("c")])
    assert [s.state for s in states] == ["error", "ready"] and order == ["c"]
    assert "⚠ broken: chỉ mục lỗi" in code_tools._stale(states)


async def test_ac5_ensure_on_an_unchanged_repo_writes_nothing(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    await service.index(a)
    writes = service.store.conn.total_changes
    await service.ensure([a])
    await service.index(a)
    assert service.store.conn.total_changes == writes


# ---- index.db upkeep: checkpoint, VACUUM ----------------------------------------------------------------------------


async def test_ac6_a_pass_leaves_an_empty_wal(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    assert (await service.index(git_repo(tmp_path, "a", 30))).state == "ready"
    assert wal_bytes(service) == 0


async def test_ac6_a_failed_pass_leaves_an_empty_wal_too(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a", 30)
    real = local_source(a.path)  # type: ignore[arg-type]

    class Broken:
        def commit(self) -> str:
            return real.commit()

        def files(self) -> Any:
            return real.files()

        def read_many(self, _files: Any) -> Any:
            raise RuntimeError("disk gone")

    async def source(_repo: Repo) -> Any:
        return Broken()

    service.source = source  # type: ignore[method-assign]
    state = await service.index(a)
    assert state.state == "error" and "disk gone" in str(state.error)
    assert wal_bytes(service) == 0


async def test_ac7_drop_vacuums_and_keeps_the_other_repo(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    await service.index(git_repo(tmp_path, "big", 60))
    await service.index(git_repo(tmp_path, "small", 5))
    size = Path(service.store.path).stat().st_size
    assert await service.drop("big") is True
    assert service.store.repo("big") is None
    assert service.store.one("SELECT count(*) FROM files")[0] == service.store.one(  # type: ignore[index]
        "SELECT count(*) FROM files f JOIN repos r ON r.id = f.repo_id WHERE r.slug = 'small'")[0]  # fmt: skip
    assert Path(service.store.path).stat().st_size < size
    assert service.query.outline("small", "gen/m1.py") is not None


async def test_ac7_drop_of_an_unknown_repo_is_false(tmp_path: Path) -> None:
    assert await service_in(tmp_path).drop("nope") is False


# ---- AO-86: a tool never runs a pass itself and waits for one INDEX_WAIT_S at most; a pass stops at shutdown ---------


def gated_source(service: CodeIntelService) -> tuple[asyncio.Event, list[str]]:
    """Passes wait for the gate before they read their source (a big repo after a restart); the list counts them."""
    gate, started = asyncio.Event(), []
    real = service.source

    async def source(repo: Repo) -> Any:
        started.append(repo.slug)
        await gate.wait()
        return await real(repo)

    service.source = source  # type: ignore[method-assign]
    return gate, started


async def left_indexing(tmp_path: Path, service: CodeIntelService) -> Repo:
    """What a killed office leaves (20/12 09:33): a repo indexed once, behind its source, its row stuck 'indexing'."""
    a = git_repo(tmp_path, "a")
    await service.index(a)
    add_function(a)
    service.store.ensure_repo("a", state="indexing")
    return a


async def ready_soon(service: CodeIntelService, repo: Repo) -> None:
    async def ready() -> bool:
        state = (await service.status([repo]))[0]
        return state.state == "ready" and not state.updating

    end = time.monotonic() + 15
    while not await ready():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.05)


async def test_ac1_code_outline_answers_while_the_pass_of_another_repo_holds_the_lock(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a, big = git_repo(tmp_path, "a"), git_repo(tmp_path, "big")
    await service.index(a)
    add_function(a)
    gate, started = gated_source(service)
    sweep = asyncio.create_task(service.ensure([big]))  # a pass that holds the lock until the gate opens
    await wait_until(lambda: started == ["big"])

    text = await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, tool_ctx(service, [a])), timeout=21)

    gate.set()
    await sweep
    assert "f_1" in text and "đang cập nhật" in text


async def test_ac2_code_outline_on_a_repo_left_indexing_answers_from_its_index(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = await left_indexing(tmp_path, service)
    gate, _ = gated_source(service)

    text = await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, tool_ctx(service, [a])), timeout=5)

    gate.set()
    assert "f_1" in text and "added" not in text
    assert "đang cập nhật" in text


async def test_ac2_a_repo_left_indexing_gets_one_background_pass_for_two_calls(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = await left_indexing(tmp_path, service)
    gate, started = gated_source(service)
    ctx = tool_ctx(service, [a])
    await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)
    await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, ctx), timeout=5)

    gate.set()
    await ready_soon(service, a)

    assert started == ["a"]
    assert service.store.repo("a")["indexed_commit"] == git(a.path, "rev-parse", "HEAD")  # type: ignore[arg-type,index]


async def test_ac2_repo_list_on_a_repo_left_indexing_answers_at_once(tmp_path: Path) -> None:
    """AO-87 (20/12 10:32): repo_list right after a restart waited 8 minutes for a pass."""
    service = service_in(tmp_path)
    a = await left_indexing(tmp_path, service)
    gate, _ = gated_source(service)

    text = await asyncio.wait_for(code_tools.repo_list({}, tool_ctx(service, [a])), timeout=5)

    gate.set()
    assert text.startswith("- a: indexing (đang cập nhật)")


async def test_ac3_a_tool_on_a_repo_never_indexed_says_use_read_grep_after_the_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_tools, "INDEX_WAIT_S", 0.2)
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    gate, _ = gated_source(service)

    with pytest.raises(code_tools.ToolError, match="Chỉ mục đang cập nhật, dùng Read/Grep"):
        await asyncio.wait_for(code_tools.code_outline({"path": "gen/m1.py"}, tool_ctx(service, [a])), timeout=5)

    gate.set()


async def test_ac3_the_first_pass_goes_on_after_the_tool_gave_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_tools, "INDEX_WAIT_S", 0.2)
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    gate, _ = gated_source(service)
    with pytest.raises(code_tools.ToolError):
        await code_tools.code_search({"query": "f_1"}, tool_ctx(service, [a]))

    gate.set()
    await ready_soon(service, a)

    assert service.store.repo("a")["indexed_commit"] == git(a.path, "rev-parse", "HEAD")  # type: ignore[arg-type,index]


async def test_ac3_a_first_pass_done_within_the_limit_answers_as_usual(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")

    text = await code_tools.code_outline({"path": "gen/m1.py"}, tool_ctx(service, [a]))

    assert "f_1" in text and "Read/Grep" not in text and "đang cập nhật" not in text


async def test_ac3_repo_list_answers_within_the_limit_while_a_first_pass_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_tools, "INDEX_WAIT_S", 0.2)
    service = service_in(tmp_path)
    a = git_repo(tmp_path, "a")
    gate, _ = gated_source(service)

    text = await asyncio.wait_for(code_tools.repo_list({}, tool_ctx(service, [a])), timeout=5)

    gate.set()
    assert "- a:" in text and "(đang cập nhật)" in text


def change_modules(repo: Repo, n: int) -> None:
    assert repo.path is not None
    for i in range(n):
        target = repo.path / f"gen/m{i}.py"
        target.write_text(target.read_text(encoding="utf-8") + f"\n\ndef added_{i}() -> int:\n    return {i}\n", encoding="utf-8")
    git(repo.path, "add", "-A")
    git(repo.path, *IDENT, "commit", "-q", "-m", "change every module")


def stop_on_read(source: Any, stop: threading.Event, at: int) -> list[str]:
    """The office starts to shut down while the pass reads its `at`-th file; returns the files it read."""
    read = source.read_many
    seen: list[str] = []

    def read_many(files: Any) -> Any:
        for f, data in read(files):
            seen.append(f.path)
            if len(seen) == at:
                stop.set()
            yield f, data

    source.read_many = read_many
    return seen


def index_stopped_at_second_file(tmp_path: Path) -> tuple[IndexStore, Repo, str, list[str]]:
    store = IndexStore(tmp_path / "index.db")
    a = git_repo(tmp_path, "a", 5)
    index_repo(store, "a", local_source(a.path))  # type: ignore[arg-type]
    old = git(a.path, "rev-parse", "HEAD")  # type: ignore[arg-type]
    change_modules(a, 5)
    source, stop = local_source(a.path), threading.Event()  # type: ignore[arg-type]
    seen = stop_on_read(source, stop, 2)
    index_repo(store, "a", source, stop=stop)
    return store, a, old, seen


def test_ac6_a_pass_told_to_stop_reads_no_file_after_the_current_one(tmp_path: Path) -> None:
    _, _, _, seen = index_stopped_at_second_file(tmp_path)

    assert len(seen) == 2


def test_ac6_a_stopped_pass_keeps_the_commit_and_the_files_it_had(tmp_path: Path) -> None:
    store, _, old, _ = index_stopped_at_second_file(tmp_path)

    row = store.repo("a")
    assert (row["indexed_commit"], row["state"]) == (old, "ready")  # type: ignore[index]
    assert CodeQuery(store).search("added_", ["a"]) == []


async def test_ac7_stop_ends_a_running_pass_within_two_seconds(tmp_path: Path) -> None:
    service = service_in(tmp_path)
    big = git_repo(tmp_path, "big", 300)
    in_tx = slow_passes(service, {"big": 0.05})  # ~15 s of writing
    running = asyncio.create_task(service.index(big))
    await wait_until(in_tx["big"].is_set)

    started = time.monotonic()
    service.stop()
    service.close()
    state = await asyncio.wait_for(running, timeout=2)

    assert time.monotonic() - started <= 2
    assert state.indexed_commit is None


async def test_ac7_a_locked_checkpoint_after_a_pass_is_only_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    service = service_in(tmp_path)

    def locked() -> None:
        raise sqlite3.OperationalError("database table is locked")

    service.store.checkpoint = locked  # type: ignore[method-assign]

    state = await service.index(git_repo(tmp_path, "a"))

    assert state.state == "ready"
    assert "checkpoint of index.db failed: database table is locked" in caplog.text
