"""AO-86: an office tool that does not answer within CALL_LIMIT_S is cancelled and the model gets an error, except
stage_complete (the office's checks have their own limit)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from minions.tools import registry
from minions.tools.registry import BoundTool, ToolDef, ToolError, schema


def bound(name: str, handler: registry.Handler) -> BoundTool:
    definition = ToolDef(name=name, description="a tool", input_schema=schema({}), handler=handler, read_only=True)
    return BoundTool(definition, SimpleNamespace())  # type: ignore[arg-type]


async def never_answers(_args: dict[str, Any], _ctx: Any) -> str:
    await asyncio.Event().wait()
    return "never"


async def slow_check(_args: dict[str, Any], _ctx: Any) -> str:
    await asyncio.sleep(0.3)
    return "Checks passed"


@pytest.fixture
def short_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "CALL_LIMIT_S", 0.1)


async def test_ac4_a_tool_past_the_limit_gives_an_error_naming_it_and_the_limit(short_limit: None) -> None:
    tool = bound("ticket_get", never_answers)

    with pytest.raises(ToolError, match=r"^ticket_get không trả lời sau 0\.1 s: lời gọi đã bị huỷ"):
        await asyncio.wait_for(tool.call({}), timeout=5)


async def test_ac4_a_tool_past_the_limit_is_cancelled(short_limit: None) -> None:
    cancelled = asyncio.Event()

    async def handler(_args: dict[str, Any], _ctx: Any) -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "never"

    with pytest.raises(ToolError):
        await asyncio.wait_for(bound("jira_issue", handler).call({}), timeout=5)

    assert cancelled.is_set()


async def test_ac4_a_tool_within_the_limit_answers_as_it_is(short_limit: None) -> None:
    async def quick(_args: dict[str, Any], _ctx: Any) -> str:
        return "AO-86 · code_outline treo 13 phút"

    assert await bound("ticket_get", quick).call({}) == "AO-86 · code_outline treo 13 phút"


async def test_ac5_stage_complete_past_the_limit_is_not_cancelled(short_limit: None) -> None:
    assert await bound("stage_complete", slow_check).call({}) == "Checks passed"


async def test_ac5_a_name_close_to_stage_complete_is_still_cancelled(short_limit: None) -> None:
    with pytest.raises(ToolError, match="^stage_info "):
        await bound("stage_info", slow_check).call({})


def test_ac4_the_limit_is_fifteen_minutes() -> None:
    assert registry.CALL_LIMIT_S == 900.0
    assert sorted(registry.UNLIMITED_TOOLS) == ["stage_complete"]
