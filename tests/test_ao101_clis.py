"""AO-101: the nine coding-agent CLIs on the Kết nối page (AC-9) and the four new ACP profiles (AC-10). No real CLI:
PATH holds empty stand-ins (test_cli_preflight.py), the sign-in commands answer through a fake, and the ACP turns run
against the scripted agent of AO-70 (tests/fake_cli_agent.py) in place of each CLI."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mimions.app import Office
from mimions.domain.cli_agents import COPILOT, GOOSE, KIMI_CLI, MISTRAL_VIBE, PROFILES, CliProfile
from mimions.domain.run import TurnStatus
from mimions.ports.connection import ConnectionSpec, ConnectorError
from mimions.runtimes.acp import AcpRuntime
from mimions.web.server import create_app

from .test_cli_preflight import Cli, bin_dir, cli, install, office, runtime  # noqa: F401
from .test_cli_runtimes import AGENT, Gate, Sink, agent_log, gone_within, long_started, run, spec_for, wait_for, workspace  # noqa: F401
from .test_providers import HEADERS, TOKEN

NEW = [COPILOT, GOOSE, KIMI_CLI, MISTRAL_VIBE]
NEW_IDS = [p.prefix for p in NEW]


@pytest.fixture
async def client(office: Office) -> AsyncIterator[httpx.AsyncClient]:  # noqa: F811
    app = create_app(office, TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765", headers=HEADERS) as c:
        await c.get(f"/login?t={TOKEN}")
        yield c


async def states(client: httpx.AsyncClient) -> dict[str, str]:
    return {card["prefix"]: card["state"] for card in (await client.get("/api/setup/clis")).json()}


# ---- AC-9: one card per CLI with its state ------------------------------------------------------------------------


async def test_ao101_ac9_nothing_installed_reads_not_installed_for_all_nine(client: httpx.AsyncClient) -> None:
    found = await states(client)

    assert found == dict.fromkeys(["kiro", "codex", "gemini-cli", "opencode", "qwen-code", "copilot", "goose", "kimi-cli", "mistral-vibe"], "not_installed")  # TC-26


@pytest.mark.parametrize(
    ("commands", "prefix", "code", "expected"),
    [
        (("kiro-cli",), "kiro", 1, "signed_out"),
        (("kiro-cli",), "kiro", 0, "ready"),
        (("codex-acp", "codex"), "codex", 1, "signed_out"),
        (("codex-acp", "codex"), "codex", 0, "ready"),
        (("opencode",), "opencode", 1, "signed_out"),
        (("opencode",), "opencode", 0, "ready"),
        (("gemini",), "gemini-cli", 0, "unchecked"),
        (("qwen",), "qwen-code", 0, "unchecked"),
        (("copilot",), "copilot", 0, "unchecked"),
        (("goose",), "goose", 0, "unchecked"),
        (("kimi",), "kimi-cli", 0, "unchecked"),
        (("vibe-acp",), "mistral-vibe", 0, "unchecked"),
    ],
)
async def test_ao101_ac9_installed_cli_reads_its_sign_in_state(
    client: httpx.AsyncClient, cli: Cli, bin_dir: Path, commands: tuple[str, ...], prefix: str, code: int, expected: str  # noqa: F811
) -> None:
    install(bin_dir, *commands)
    cli.codes = dict.fromkeys(commands, code)

    found = await states(client)

    assert found[prefix] == expected  # TC-26


async def test_ao101_ac9_every_card_has_install_and_sign_in_commands(client: httpx.AsyncClient) -> None:
    cards = (await client.get("/api/setup/clis")).json()

    assert [c["prefix"] for c in cards if not c["install"] or not c["sign_in"]] == []  # TC-27


async def test_ao101_ac9_check_of_one_cli_answers_only_that_card(client: httpx.AsyncClient, bin_dir: Path) -> None:  # noqa: F811
    install(bin_dir, "goose")

    cards = (await client.get("/api/setup/clis", params={"prefix": "goose"})).json()

    assert [(c["prefix"], c["state"], c["install"]) for c in cards] == [("goose", "unchecked", GOOSE.install)]  # TC-27


async def test_ao101_ac9_check_of_an_unknown_cli_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/setup/clis", params={"prefix": "aider"})

    assert (response.status_code, response.json()["detail"]) == (404, "Không có CLI 'aider'")  # TC-27


def test_ao101_ac9_nine_profiles_reserve_their_prefixes() -> None:
    assert sorted(PROFILES) == ["codex", "copilot", "gemini-cli", "goose", "kimi-cli", "kiro", "mistral-vibe", "opencode", "qwen-code"]


# ---- AC-10: the four new CLIs over ACP, through the gate -----------------------------------------------------------


@pytest.mark.parametrize("profile", NEW, ids=NEW_IDS)
async def test_ao101_ac10_write_outside_the_workspace_is_refused_by_the_gate(workspace: Path, profile: CliProfile) -> None:  # noqa: F811
    gate = Gate(workspace)

    await run(profile, spec_for(workspace, "WRITE_OUTSIDE", f"{profile.prefix}:m1"), gate)

    refused: dict[str, Any] = agent_log(workspace)["write"]
    assert ([tool for tool, _ in gate.calls], "is outside this ticket's workspace" in refused["error"], (workspace.parent / "ngoai.txt").exists()) == (["Write"], True, False)  # TC-29


@pytest.mark.parametrize("profile", NEW, ids=NEW_IDS)
async def test_ao101_ac10_cancelled_turn_ends_cancelled_and_stops_the_cli(workspace: Path, profile: CliProfile) -> None:  # noqa: F811
    runtime = AcpRuntime(profile, command=AGENT)
    turn = asyncio.create_task(runtime.run_turn(spec_for(workspace, "LONG", f"{profile.prefix}:m1"), Gate(workspace), Sink()))
    await wait_for(lambda: long_started(workspace))
    pid = runtime.pid("run_c1")

    await runtime.cancel("run_c1")
    result = await asyncio.wait_for(turn, 20)

    assert (result.status, gone_within(pid, 5.0)) == (TurnStatus.CANCELLED, True)  # TC-30


async def test_ao101_ac10_provider_connection_cannot_take_a_new_cli_prefix(office: Office) -> None:  # noqa: F811
    spec = ConnectionSpec(id="goose", use="openai_compatible", config={"base_url": "https://openrouter.ai/api/v1"})

    with pytest.raises(ConnectorError, match="id 'goose' đã là tên runtime"):
        await office.connections.save(spec)  # TC-31
