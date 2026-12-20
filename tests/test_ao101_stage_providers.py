"""AO-101 AC-14: one ticket whose build runs on Claude and whose reviewer runs on a model provider. A real Office runs
the build on a scripted Claude and the review_clean check on the real OpenAI compatible runtime over an
httpx.MockTransport; each run keeps its own model and cost."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import TurnResult, TurnStatus, Usage
from mimions.runtimes.openai_compat import OpenAICompatRuntime
from mimions.runtimes.router import RuntimeRouter
from mimions.runtimes.session_store import DbSessionStore

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_providers import CLOUD, MODEL, PRICED, FakeApi, connect
from .test_quality import change, findings, review_ticket

BUILD_MODEL = "claude-opus-5-5"
REVIEWER = f"openrouter:{MODEL}"


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def claude() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, api, claude) -> AsyncIterator[Office]:
    settings = Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, check_round_limit=0, checks_off=[], ai_model=BUILD_MODEL)
    o = Office(settings, runtime=claude)
    o.providers.transport = httpx.MockTransport(api)
    o.runtime = RuntimeRouter(claude, FakeRuntime(scripts=[]), OpenAICompatRuntime(o.providers.resolve, DbSessionStore(o.db)), is_provider=o.providers.is_provider)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


def review_answer(usage: dict[str, int] | None) -> dict:
    reply: dict = {"choices": [{"message": {"role": "assistant", "content": findings()}}]}
    if usage is not None:
        reply["usage"] = usage
    return reply


async def build_then_review(office: Office, claude: FakeRuntime, tmp_path: Path) -> dict[str, tuple[str, float | None, bool]]:
    """The build turn on Claude finishes its stage, so review_clean runs the reviewer; returns purpose → (model, cost,
    cost not measured) of each run."""
    office.settings.stage_models = {**office.settings.stage_models, "reviewer": REVIEWER}
    ticket_id = await review_ticket(office, tmp_path)

    async def work(ctx: TurnCtx) -> TurnResult:
        change(ctx)
        await ctx.office("stage_complete", {"summary": "xong"})
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", usage=Usage(input_tokens=100, output_tokens=10, model=ctx.spec.model or ""), cost_usd=0.42)

    claude.scripts.append(work)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.scheduler.wait_idle(timeout=30)
    sql = "SELECT r.id, r.purpose FROM runs r JOIN stage_runs s ON s.id = r.stage_run_id WHERE r.ticket_id = ? AND s.stage = 'build'"
    runs = {r["purpose"] or "build": await office.runs.get(r["id"]) for r in await office.db.fetchall(sql, (ticket_id,))}
    return {purpose: (run.usage.model, run.cost_usd, run.usage.cost_unmeasured) for purpose, run in runs.items()}


async def test_ao101_ac14_build_on_claude_then_review_on_provider_keep_their_own_model_and_cost(office: Office, api: FakeApi, claude: FakeRuntime, tmp_path: Path) -> None:
    await connect(office, base_url=CLOUD, models=PRICED)
    api.replies = [review_answer({"prompt_tokens": 1000, "completion_tokens": 100})]

    runs = await build_then_review(office, claude, tmp_path)

    assert runs == {"build": (BUILD_MODEL, 0.42, False), "reviewer": (REVIEWER, 0.0045, False)}  # TC-37


async def test_ao101_ac14_provider_without_usage_marks_only_the_review_run_unmeasured(office: Office, api: FakeApi, claude: FakeRuntime, tmp_path: Path) -> None:
    await connect(office, base_url=CLOUD, models=PRICED)
    api.replies = [review_answer(None)]

    runs = await build_then_review(office, claude, tmp_path)

    assert runs == {"build": (BUILD_MODEL, 0.42, False), "reviewer": (REVIEWER, 0.0, True)}  # TC-38
