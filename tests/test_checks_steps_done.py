"""AO-8: steps_done does not wait for a step that only calls stage_complete (it cannot be ticked before the check runs)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from minions.domain.stage import StageDef, Step
from minions.services.checks import check_steps_done
from minions.tools.stage_tools import STAGE_TOOLS


def ctx(*steps: tuple[str, bool]):
    run = SimpleNamespace(steps=[Step(text=t, done=d) for t, d in steps])
    return SimpleNamespace(stage_run=run, stage=StageDef(id="build", requires_steps=True))


@pytest.mark.parametrize("finish", ["Gọi stage_complete", "Call stage_complete", "stage_complete", "Gọi `stage_complete` (summary)", "chạy stage complete."])
async def test_ac1_finish_step_left_open_passes(finish):
    result = await check_steps_done(ctx(("Sửa checks.py", True), ("Viết test", True), (finish, False)))
    assert result.status == "passed"


@pytest.mark.parametrize("other", ["Viết test", "Sửa stage_complete trong services/stages.py"])
async def test_ac2_other_step_left_open_fails(other):
    result = await check_steps_done(ctx(("Sửa checks.py", True), (other, False), ("Gọi stage_complete", False)))
    assert result.status == "failed"
    assert other[:80] in result.summary
    assert "còn 1 bước" in result.summary


async def test_no_steps_still_required():
    result = await check_steps_done(ctx())
    assert result.status == "failed"


def test_ac3_plan_steps_description_says_not_a_step():
    tool = next(t for t in STAGE_TOOLS if t.name == "plan_steps")
    assert "Do not list calling stage_complete as a step" in tool.description
