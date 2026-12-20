"""AO-70: a ticket run on a CLI (scripted ACP agent tests/fake_cli_agent.py in place of the CLI): a sign-in error waits
for a sign-in, the CLI's tokens are priced from services/pricing.py and marked estimated, a CLI that reports none reads
"không đo được" and never 0. A word in the ticket's title picks what the fake CLI does."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.cli_agents import PROFILES
from minions.domain.run import Run, Usage
from minions.domain.usage import cost_text, usage_text
from minions.runtimes.acp import AcpRuntime
from minions.runtimes.router import RuntimeRouter
from minions.services import pricing

from .fakes import FakeRuntime
from .seed import seed_db
from .test_network_wait import start

AGENT = [sys.executable, str(Path(__file__).parent / "fake_cli_agent.py")]


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    clis = {prefix: AcpRuntime(profile, command=AGENT) for prefix, profile in PROFILES.items()}
    runtime = RuntimeRouter(FakeRuntime(scripts=[]), clis["kiro"], clis=clis)  # type: ignore[arg-type]
    values = {"approval_wait_s": 0.05, "corrective_turns": 0, "transient_retry_delays_s": [0, 0, 0]}
    o = Office(Settings(data_dir=tmp_path / "home", **values), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


async def only_run(office: Office, title: str, model: str) -> Run:
    ticket = await start(office, title, model=model)
    [run] = await office.runs.for_ticket(ticket.id)
    return run


# ---- AC-11: a sign-in error in the middle of a turn → waits for a sign-in ----------------------------------------------


async def test_ac11_a_cli_sign_in_error_fails_the_run_as_auth_and_waits_for_a_sign_in(office: Office) -> None:
    ticket = await start(office, "Sửa CLI_AUTH_FAIL", model="qwen-code:m2")

    [run] = await office.runs.for_ticket(ticket.id)
    [wake] = await office.wakes.sign_in_waits()
    assert run.error_kind == "auth"
    assert (wake.ticket_id, wake.payload["sign_in"]["runtime"]) == (ticket.id, "Qwen Code")


async def test_ac11_another_cli_error_does_not_wait_for_a_sign_in(office: Office) -> None:
    run = await only_run(office, "Sửa CLI_INTERNAL_FAIL", "qwen-code:m2")

    assert run.error_kind != "auth"
    assert await office.wakes.sign_in_waits() == []


async def test_ac11_a_cli_network_error_without_a_fixed_api_fails_without_a_network_wait(office: Office) -> None:
    run = await only_run(office, "Sửa CLI_NETWORK_FAIL", "gemini-cli:m1")

    assert run.error_kind == "network"
    assert await office.wakes.network_waits() == []


# ---- AC-12: reported tokens → a cost estimated from the price table ---------------------------------------------------


async def test_ac12_cli_tokens_of_a_priced_model_cost_the_table_estimate(office: Office) -> None:
    run = await only_run(office, "Export CSV", "opencode:anthropic/claude-sonnet-5-5")

    expected = pricing.estimate(Usage(input_tokens=1000, output_tokens=200, model="claude-sonnet-5-5"))
    assert (run.usage.input_tokens, run.usage.output_tokens) == (1000, 200)
    assert run.cost_usd == pytest.approx(expected)
    assert run.usage.cost_estimated is True


async def test_ac12_cli_tokens_of_a_model_without_a_price_keep_tokens_and_cost_unmeasured(office: Office) -> None:
    run = await only_run(office, "Export CSV", "codex:gpt-5")

    assert (run.usage.input_tokens, run.usage.output_tokens) == (1000, 200)
    assert run.usage.cost_unmeasured is True
    assert cost_text(run.usage.model_dump(), run.cost_usd) == "không đo được"


def test_ac12_an_estimated_cost_reads_estimated() -> None:
    assert cost_text({"input_tokens": 1000, "output_tokens": 200, "cost_estimated": True}, 0.004) == "<$0.01 (ước tính)"


# ---- AC-13: no tokens reported → "không đo được", never 0 ----------------------------------------------------------


async def test_ac13_a_cli_that_reports_no_usage_reads_not_measured(office: Office) -> None:
    run = await only_run(office, "Export CLI_NO_USAGE", "gemini-cli:m1")

    assert (run.usage.unmeasured, run.usage.cost_unmeasured) == (True, True)
    assert (usage_text(run.usage.model_dump()), cost_text(run.usage.model_dump(), run.cost_usd)) == ("không đo được", "không đo được")


async def test_ac13_the_stage_token_line_of_a_cli_that_reports_no_usage_reads_not_measured(office: Office) -> None:
    ticket = await start(office, "Export CLI_NO_USAGE", model="gemini-cli:m1")

    [stage_run] = await office.stages.runs(ticket.id)
    assert usage_text(stage_run.usage) == "không đo được"


async def test_ac13_a_cli_that_reports_zero_tokens_reads_zero(office: Office) -> None:
    run = await only_run(office, "Export CLI_ZERO_USAGE", "gemini-cli:m1")

    assert run.usage.unmeasured is False
    assert usage_text(run.usage.model_dump()) == "0 tok"
