"""AO-72: tokens and cost read the same in every channel (BR-6). The cases are shared with tests/js/usage.test.mjs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mimions.channels.tg_format import usage_line
from mimions.cli_watch import line
from mimions.domain.run import Run, RunKind, RunStatus, Usage
from mimions.domain.usage import cost_text, format_cost, format_tokens, usage_text
from mimions.engine.activity import ActivityTracker

from .test_ticket_models import office, runtime  # noqa: F401  (fixtures)

CASES = json.loads((Path(__file__).parent / "fixtures" / "usage_format.json").read_text(encoding="utf-8"))
UNMEASURED_TURN = {"status": "completed", "usage": {"unmeasured": True, "model": "openrouter:deepseek/deepseek-chat"}, "cost_usd": 0}


@pytest.mark.parametrize(("count", "text"), [(c["count"], c["text"]) for c in CASES["tokens"]])
def test_ac9_token_count_reads_as_the_shared_case(count, text):
    assert format_tokens(count) == text


@pytest.mark.parametrize(("usd", "text"), [(c["usd"], c["text"]) for c in CASES["cost"]])
def test_ac9_cost_reads_as_the_shared_case(usd, text):
    assert format_cost(usd) == text


@pytest.mark.parametrize(("usage", "text"), [(c["usage"], c["text"]) for c in CASES["usage"]], ids=[c["name"] for c in CASES["usage"]])
def test_ac8_usage_reads_as_the_shared_case(usage, text):
    assert usage_text(usage) == text


def test_ac10_local_model_turn_costs_zero_dollars():
    assert cost_text({"input_tokens": 5000, "model": "ollama:qwen2.5-coder:32b"}, 0.0) == "$0"


def test_ac10_paid_model_measured_at_zero_reads_zero_not_under_a_cent():
    assert cost_text({"input_tokens": 0, "model": "claude-opus-5-5"}, 0.0) == "$0"


def test_ac8_provider_without_a_price_reads_cost_not_measured():
    assert cost_text({"input_tokens": 1200, "cost_unmeasured": True}, None) == "không đo được"


def test_ac8_timeline_turn_end_of_an_unmeasured_turn_says_not_measured():
    title = ActivityTracker().classify("run_1", "turn", UNMEASURED_TURN).title

    assert title == "Xong lượt · không đo được · openrouter:deepseek/deepseek-chat"


def test_ac8_telegram_usage_line_of_an_unmeasured_turn_says_not_measured():
    text = usage_line({"unmeasured": True}, {}, None, None)

    assert text == "không đo được · $0"


async def test_ac8_telegram_usage_by_actor_of_an_unmeasured_run_says_not_measured(office):
    actor = await office.org.hire((await office.org.find_position("writer")).id, "Lan")
    run = await office.runs.start(Run(id="run_unmeasured", actor_id=actor.id, kind=RunKind.CHAT))
    await office.runs.finish(run.id, RunStatus.SUCCEEDED, usage=Usage(unmeasured=True, cost_unmeasured=True))

    [row] = await office.runs.usage_by_actor()

    assert f"{usage_text(row)} · {cost_text(row, row['cost_usd'])}" == "không đo được · không đo được"


def test_ac8_cli_watch_turn_end_of_an_unmeasured_turn_says_not_measured():
    text = line("turn", UNMEASURED_TURN)

    assert text == "■ kết thúc lượt (completed) · không đo được · $0"
