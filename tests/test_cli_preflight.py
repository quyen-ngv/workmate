"""AO-70: before a ticket run on a CLI the office checks the CLI is installed and, when the CLI has a command for it,
signed in. A missing CLI waits like a sign-in (AO-49): checked again every 60 s, run by itself once installed, a person
after 24 h. No real CLI: PATH points to a temporary folder where a test puts empty stand-ins, the sign-in commands
answer through a fake, the API probe goes to an `httpx.MockTransport`, the AI is a FakeRuntime."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.cli_agents import CODEX, GEMINI_CLI, KIRO, OPENCODE, QWEN_CODE, CliProfile
from minions.domain.work import Ticket, TicketStatus
from minions.services.preflight import Preflight

from .fakes import FakeRuntime
from .seed import seed_db
from .test_network_wait import Road, at, comments, start


class Cli:
    """The sign-in commands: exit with `codes[<command name>]` (0 when not listed)."""

    def __init__(self) -> None:
        self.codes: dict[str, int] = {}
        self.asked: list[list[str]] = []

    def __call__(self, argv: list[str], env: dict[str, str]) -> tuple[int, str]:
        self.asked.append([Path(argv[0]).stem, *argv[1:]])
        return self.codes.get(Path(argv[0]).stem, 0), ""


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
def cli() -> Cli:
    return Cli()


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch) -> Path:
    """The only folder on PATH, and a home without Kiro's install folders."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "home-dir"))
    return folder


@pytest.fixture
async def office(tmp_path, runtime, cli, bin_dir) -> AsyncIterator[Office]:
    values = {"approval_wait_s": 0.05, "corrective_turns": 0, "transient_retry_delays_s": [0, 0, 0]}
    o = Office(Settings(data_dir=tmp_path / "home", claude_cli_path="claude", **values), runtime=runtime)
    o.preflight = Preflight(o, run=cli, transport=httpx.MockTransport(Road(up=("https://",))))
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


def install(bin_dir: Path, *names: str) -> None:
    """Empty stand-ins for the CLIs, found on PATH like the real ones (never run: the sign-in commands are faked)."""
    for name in names:
        path = bin_dir / (f"{name}.cmd" if sys.platform == "win32" else name)
        path.write_text("exit 0\n", encoding="utf-8")
        path.chmod(0o755)


async def sign_in_wake(office: Office, ticket: Ticket):
    [wake] = [w for w in await office.wakes.sign_in_waits() if w.ticket_id == ticket.id]
    return wake


async def missing_gemini_waiting(office: Office) -> Ticket:
    return await start(office, model="gemini-cli:m1")


# ---- AC-6: no CLI on the machine → no run, the ticket says how to install and sign in --------------------------------


@pytest.mark.parametrize("profile", [CODEX, GEMINI_CLI, OPENCODE, QWEN_CODE, KIRO], ids=lambda p: p.prefix)
async def test_ac6_a_missing_cli_starts_no_run_and_names_install_and_sign_in(office: Office, runtime: FakeRuntime, profile: CliProfile) -> None:
    ticket = await start(office, model=f"{profile.prefix}:m1")

    said = await comments(office, ticket.id)
    assert await office.runs.for_ticket(ticket.id) == []
    assert f"`{profile.install}`" in said
    assert f"`{profile.sign_in}`" in said


async def test_ac6_an_installed_cli_that_is_signed_in_starts_the_run(office: Office, runtime: FakeRuntime, bin_dir: Path) -> None:
    install(bin_dir, "opencode")

    ticket = await start(office, model="opencode:a/b")

    assert len(await office.runs.for_ticket(ticket.id)) == 1


async def test_ac6_a_cli_without_a_fixed_api_starts_even_when_no_address_answers(office: Office, bin_dir: Path) -> None:
    install(bin_dir, "opencode")
    office.preflight.transport = httpx.MockTransport(Road())  # type: ignore[union-attr]  # every address is down

    ticket = await start(office, model="opencode:anthropic/claude-sonnet-5-5")

    assert len(await office.runs.for_ticket(ticket.id)) == 1
    assert await office.wakes.network_waits() == []


# ---- AC-7: the CLI installed meanwhile → the ticket runs by itself ------------------------------------------------------


async def test_ac7_a_cli_installed_while_waiting_runs_the_ticket_after_60s(office: Office, runtime: FakeRuntime, bin_dir: Path) -> None:
    ticket = await missing_gemini_waiting(office)
    wake = await sign_in_wake(office, ticket)
    install(bin_dir, "gemini")

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=60))
    await office.scheduler.wait_idle(timeout=30)

    assert len(await office.runs.for_ticket(ticket.id)) == 1
    assert await office.wakes.sign_in_waits() == []


async def test_ac7_a_check_after_59s_keeps_the_ticket_waiting(office: Office, runtime: FakeRuntime, bin_dir: Path) -> None:
    ticket = await missing_gemini_waiting(office)
    wake = await sign_in_wake(office, ticket)
    install(bin_dir, "gemini")

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=59))
    await office.scheduler.wait_idle(timeout=30)

    assert await office.runs.for_ticket(ticket.id) == []
    assert [w.id for w in await office.wakes.sign_in_waits()] == [wake.id]


# ---- AC-8: 24 hours without the CLI → a person ------------------------------------------------------------------------------


async def test_ac8_waiting_24h_for_a_missing_cli_moves_to_review(office: Office) -> None:
    ticket = await missing_gemini_waiting(office)
    wake = await sign_in_wake(office, ticket)

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(hours=24))

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.IN_REVIEW
    assert "đã chờ cài Gemini CLI quá 24 giờ" in await comments(office, ticket.id)


async def test_ac8_waiting_23h59_for_a_missing_cli_keeps_the_ticket_waiting(office: Office) -> None:
    ticket = await missing_gemini_waiting(office)
    wake = await sign_in_wake(office, ticket)

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(hours=23, minutes=59))

    assert (await office.tickets.get(ticket.id)).status == TicketStatus.TODO
    assert [w.id for w in await office.wakes.sign_in_waits()] == [wake.id]


# ---- AC-9: a CLI with a sign-in check that says no → waits for a sign-in -------------------------------------------------


async def test_ac9_codex_not_signed_in_starts_no_run_and_names_codex_login(office: Office, cli: Cli, bin_dir: Path) -> None:
    install(bin_dir, "codex-acp", "codex")
    cli.codes["codex"] = 1

    ticket = await start(office, model="codex:m1")

    assert await office.runs.for_ticket(ticket.id) == []
    assert (await sign_in_wake(office, ticket)).payload["sign_in"]["runtime"] == "Codex"
    assert "`codex login`" in await comments(office, ticket.id)
    assert cli.asked == [["codex", "login", "status"]]


async def test_ac9_codex_signed_in_starts_the_run(office: Office, cli: Cli, bin_dir: Path) -> None:
    install(bin_dir, "codex-acp", "codex")

    ticket = await start(office, model="codex:m1")

    assert len(await office.runs.for_ticket(ticket.id)) == 1


async def test_ac9_opencode_not_signed_in_names_opencode_auth_login(office: Office, cli: Cli, bin_dir: Path) -> None:
    install(bin_dir, "opencode")
    cli.codes["opencode"] = 1

    ticket = await start(office, model="opencode:a/b")

    assert await office.runs.for_ticket(ticket.id) == []
    assert "`opencode auth login`" in await comments(office, ticket.id)
    assert cli.asked == [["opencode", "auth", "list"]]


# ---- AC-10: a CLI without a sign-in check → the run starts --------------------------------------------------------------


@pytest.mark.parametrize(("executable", "model"), [("gemini", "gemini-cli:m1"), ("qwen", "qwen-code:m2")])
async def test_ac10_a_cli_without_a_sign_in_check_starts_the_run_unchecked(office: Office, cli: Cli, bin_dir: Path, executable: str, model: str) -> None:
    install(bin_dir, executable)

    ticket = await start(office, model=model)

    assert len(await office.runs.for_ticket(ticket.id)) == 1
    assert cli.asked == []
