"""An office tool that breaks answers the agent at once with an error (any exception, not only ToolError), and the
PostToolUse hooks have a timeout like PreToolUse: the CLI never waits on the office for a tool result (AO-13)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from mimions.runtimes.base import TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime, _sdk_tool, _TurnCtx
from mimions.services.review import _ReadOnlyGate
from mimions.tools.registry import ToolError


class Gate:
    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> Any:
        return None

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


class Bound:
    def __init__(self, name: str, error: BaseException | None = None, answer: str = "ok") -> None:
        self.name, self.error, self.answer = name, error, answer
        self.definition = type("D", (), {"description": "d", "input_schema": {"type": "object"}})()

    async def call(self, args: dict[str, Any]) -> str:
        if self.error is not None:
            raise self.error
        return self.answer


def _handler(bound: Bound, ctx: _TurnCtx | None = None) -> Any:
    return _sdk_tool(bound, ctx).handler


async def test_ac9_a_tool_raising_any_error_answers_with_is_error_and_a_log(caplog: pytest.LogCaptureFixture) -> None:
    broken, fine = Bound("code_outline", RuntimeError("x")), Bound("repo_list", answer="cappybara")
    ctx = _TurnCtx(Gate(), None, {"code_outline": broken, "repo_list": fine})
    with caplog.at_level(logging.ERROR, logger="mimions.runtimes.claude_sdk"):
        out = await asyncio.wait_for(_handler(broken, ctx)({}), timeout=5)
    assert out["is_error"] is True
    assert out["content"][0]["text"].startswith("code_outline failed: RuntimeError:")
    assert any("code_outline" in r.getMessage() for r in caplog.records)
    # the turn goes on: the next tool still gets its result
    assert (await _handler(fine, ctx)({}))["content"][0]["text"] == "cappybara"


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (ToolError("no such repo"), "no such repo"),
        (ValueError("bad"), "code_search failed: ValueError: bad"),
        (KeyError("k"), "code_search failed: KeyError: 'k'"),
    ],
)
async def test_ac9_error_kinds_table(error: BaseException, text: str) -> None:
    out = await _handler(Bound("code_search", error))({})
    assert out["is_error"] is True and out["content"][0]["text"] == text


async def test_ac9_a_cancelled_tool_is_not_swallowed() -> None:
    with pytest.raises(asyncio.CancelledError):
        await _handler(Bound("code_search", asyncio.CancelledError()))({})


def test_ac10_post_tool_hooks_have_the_hook_timeout() -> None:
    spec = TurnSpec(run_id="r1", prompt="p", cwd=Path.cwd(), system_prompt="s", model="m", tools=["Read"], hook_timeout_s=7)
    hooks = ClaudeSdkRuntime()._options(spec, _ReadOnlyGate(Path.cwd())).hooks
    assert hooks is not None
    assert hooks["PreToolUse"][0].timeout == 7
    assert hooks["PostToolUse"][0].timeout == 7
    assert hooks["PostToolUseFailure"][0].timeout == 7
