"""The database-backed session store: what the SDK mirrors comes back in order, once, whatever folder asks."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from minions.runtimes.session_store import DbSessionStore
from minions.store import Database

from .seed import seed_db


@pytest.fixture
async def store(tmp_path) -> AsyncIterator[DbSessionStore]:
    path = tmp_path / "office.db"
    seed_db(path)
    db = Database(path)
    await db.open()
    yield DbSessionStore(db)
    await db.close()


async def test_entries_come_back_in_order_and_a_repeated_uuid_is_kept_once(store: DbSessionStore) -> None:
    key = {"project_key": "F--work-a", "session_id": "s-1"}
    await store.append(key, [{"type": "user", "uuid": "u1", "message": {"content": "chào"}}, {"type": "title", "title": "x"}])
    await store.append(key, [{"type": "user", "uuid": "u1", "message": {"content": "chào"}}, {"type": "assistant", "uuid": "u2"}])
    assert [e.get("uuid") or e["type"] for e in await store.load(key)] == ["u1", "title", "u2"]


async def test_another_folder_loads_the_same_session_and_an_unknown_one_is_none(store: DbSessionStore) -> None:
    await store.append({"project_key": "F--work-a", "session_id": "s-1"}, [{"type": "user", "uuid": "u1"}])
    assert await store.load({"project_key": "C--elsewhere", "session_id": "s-1"}) == [{"type": "user", "uuid": "u1"}]
    assert await store.load({"project_key": "F--work-a", "session_id": "nope"}) is None
    assert await store.has("s-1") and not await store.has("nope")


async def test_subagent_transcripts_are_listed_and_deleted_with_the_session(store: DbSessionStore) -> None:
    main = {"project_key": "p", "session_id": "s-2"}
    sub = {**main, "subpath": "subagents/agent-1"}
    await store.append(main, [{"type": "user", "uuid": "m1"}])
    await store.append(sub, [{"type": "user", "uuid": "a1"}])
    assert await store.load(main) == [{"type": "user", "uuid": "m1"}] and await store.list_subkeys(main) == ["subagents/agent-1"]
    assert [s["session_id"] for s in await store.list_sessions("p")] == ["s-2"]
    await store.delete(sub)
    assert await store.load(sub) is None and await store.load(main)
    await store.append(sub, [{"type": "user", "uuid": "a1"}])
    await store.delete(main)
    assert await store.load(main) is None and await store.load(sub) is None


async def test_a_session_resumes_from_another_folder_only_when_the_database_holds_its_transcript(store: DbSessionStore) -> None:
    from minions.core.events import EventBus
    from minions.services.runs import RunService

    runs = RunService(store.db, EventBus(), lambda text: text)
    await store.db.execute("PRAGMA foreign_keys=OFF")  # sessions.actor_id: no actor needed to test the lookup
    await runs.save_session("act:c1", "act", "s-9", "F:/work/a")
    assert await runs.get_session("act:c1", "F:/work/a") == "s-9"
    assert await runs.get_session("act:c1", "F:/work/b") is None  # only the CLI's file in folder a: cannot resume in b
    await store.append({"project_key": "F--work-a", "session_id": "s-9"}, [{"type": "user", "uuid": "u1"}])
    assert await runs.get_session("act:c1", "F:/work/b") == "s-9"
    assert await runs.get_session("act:c2", "F:/work/a") is None


async def test_quiet_transcripts_no_session_refers_to_are_pruned(store: DbSessionStore) -> None:
    db = store.db
    await db.execute("PRAGMA foreign_keys=OFF")
    await db.execute("INSERT INTO sessions(key, actor_id, session_id, cwd, updated_at) VALUES ('k', 'a', 'kept', '.', '2026-01-01')")
    for sid in ("kept", "old", "fresh"):
        await store.append({"project_key": "p", "session_id": sid}, [{"type": "user", "uuid": f"{sid}-1"}])
    await db.execute("UPDATE session_entries SET created_at = '2026-01-01T00:00:00+00:00' WHERE session_id IN ('kept', 'old')")
    assert await store.prune() == 1
    assert await store.has("kept") and await store.has("fresh") and not await store.has("old")


async def _age(store: DbSessionStore, session_id: str, at: str = "2026-01-01T00:00:00+00:00", *, subpath: str | None = None) -> None:
    sql, args = "UPDATE session_entries SET created_at = ? WHERE session_id = ?", [at, session_id]
    if subpath is not None:
        sql, args = sql + " AND subpath = ?", [*args, subpath]
    await store.db.execute(sql, tuple(args))


async def test_pruning_an_old_session_drops_its_subagent_transcripts_too(store: DbSessionStore) -> None:
    main = {"project_key": "p", "session_id": "old"}
    sub = {**main, "subpath": "subagents/agent-1"}
    await store.append(main, [{"type": "user", "uuid": "m1"}])
    await store.append(sub, [{"type": "user", "uuid": "a1"}])
    await _age(store, "old")
    assert await store.prune() == 2
    assert await store.load(main) is None and await store.load(sub) is None and await store.list_subkeys(main) == []


async def test_a_fresh_subagent_line_keeps_the_whole_old_session(store: DbSessionStore) -> None:
    main = {"project_key": "p", "session_id": "busy"}
    sub = {**main, "subpath": "subagents/agent-1"}
    await store.append(main, [{"type": "user", "uuid": "m1"}])
    await store.append(sub, [{"type": "user", "uuid": "a1"}])
    await _age(store, "busy", subpath="")
    assert await store.prune() == 0
    assert await store.load(main) == [{"type": "user", "uuid": "m1"}] and await store.load(sub) == [{"type": "user", "uuid": "a1"}]


async def test_prune_threshold_follows_older_than_days_and_an_empty_database_returns_zero(store: DbSessionStore) -> None:
    assert await store.prune() == 0
    await store.append({"project_key": "p", "session_id": "s"}, [{"type": "user", "uuid": "u1"}])
    await _age(store, "s", (datetime.now(UTC) - timedelta(days=3)).isoformat())
    assert await store.prune(older_than_days=5) == 0 and await store.has("s")
    assert await store.prune(older_than_days=2) == 1 and not await store.has("s")
