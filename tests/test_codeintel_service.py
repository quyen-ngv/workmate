"""The office side of code intelligence: the background indexing loop."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mimions.services.codeintel import CodeIntelService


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
