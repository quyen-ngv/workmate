"""AO-98: with the office's own Claude token, a refused token holds tickets until a new one is saved (never the
owner's ~/.claude), and the token never shows in a log line, a run's error or a ticket comment. The sign-in check
answers through a fake, the AI is a FakeRuntime."""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.run import TurnResult, TurnStatus, Usage
from mimions.security.redact import MASK, RedactFilter, Redactor
from mimions.services.preflight import Preflight

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_network_wait import Road, at, comments, start
from .test_preflight import SIGNED_IN, SIGNED_OUT, Cli

NOT_LOGGED_IN = "Not logged in · Please run /login"


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
def cli() -> Cli:
    return Cli()


@pytest.fixture
async def office(tmp_path, monkeypatch, runtime, cli) -> AsyncIterator[Office]:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    values = {"approval_wait_s": 0.05, "corrective_turns": 0, "transient_retry_delays_s": [0, 0, 0]}
    o = Office(Settings(data_dir=tmp_path / "home", claude_cli_path="claude", **values), runtime=runtime)
    o.preflight = Preflight(o, run=cli, transport=httpx.MockTransport(Road(up=("https://",))))
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


def _fake_token() -> str:
    return f"sk-ant-oat01-{secrets.token_urlsafe(32)}"


def _fails_with(error: str):
    async def script(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.ERROR, error=error, usage=Usage(input_tokens=800), cost_usd=0.2)

    return script


async def _sign_in_wake(office: Office, ticket):
    [wake] = [w for w in await office.wakes.sign_in_waits() if w.ticket_id == ticket.id]
    return wake


# ---- AC-12: the token never reaches a log line, a run's error or a comment --------------------------------------------


def _logged(redact: Redactor, write) -> str:
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(logging.Formatter().format(record))  # type: ignore[method-assign]
    handler.addFilter(RedactFilter(redact))
    logger = logging.getLogger("tests.ao98")
    logger.addHandler(handler)
    try:
        write(logger)
    finally:
        logger.removeHandler(handler)
    return "\n".join(records)


def test_ac12_log_line_and_traceback_with_token_are_masked() -> None:
    redact, token = Redactor(), _fake_token()
    redact.register(token)

    def write(logger: logging.Logger) -> None:
        try:
            raise RuntimeError(f"CLI exited: CLAUDE_CODE_OAUTH_TOKEN={token}")
        except RuntimeError:
            logger.exception("claude run %s failed with %s", "run_1", token)

    text = _logged(redact, write)

    assert token not in text  # TC-22
    assert text.count(MASK) == 2


def test_ac12_token_outside_known_patterns_is_masked_once_registered() -> None:
    redact, token = Redactor(), f"oat-{secrets.token_hex(20)}"
    redact.register(token)

    text = _logged(redact, lambda logger: logger.warning("stderr: %s", token))

    assert text == f"stderr: {MASK}"  # TC-24


async def test_ac12_run_error_with_token_is_masked_in_run_and_comment(office: Office, runtime: FakeRuntime) -> None:
    token = _fake_token()
    office.claude_login.save(token)
    runtime.scripts += [_fails_with(f"Error: spawn failed, env CLAUDE_CODE_OAUTH_TOKEN={token}")]

    ticket = await start(office)

    [run] = await office.runs.for_ticket(ticket.id)
    events = await office.db.fetchall("SELECT payload_json FROM run_events WHERE run_id = ?", (run.id,))
    assert token not in (run.error or "")  # TC-23
    assert MASK in (run.error or "")
    assert token not in await comments(office, ticket.id)
    assert all(token not in e["payload_json"] for e in events)


# ---- AC-13: a refused token → a sign-in wait that names `claude setup-token` ------------------------------------------


async def test_ac13_token_refused_mid_run_waits_and_names_setup_token(office: Office, runtime: FakeRuntime) -> None:
    office.claude_login.save(_fake_token())
    runtime.scripts += [_fails_with(NOT_LOGGED_IN)]

    ticket = await start(office)

    said = await comments(office, ticket.id)
    assert (await _sign_in_wake(office, ticket)).payload["sign_in"]["runtime"] == "Claude"  # TC-25
    assert "tạo token mới bằng `claude setup-token` rồi nhập ở Cài đặt" in said
    assert "/login`" not in said


async def test_ac13_new_token_saved_releases_the_wait(office: Office, runtime: FakeRuntime) -> None:
    office.claude_login.save(_fake_token())
    runtime.scripts += [_fails_with(NOT_LOGGED_IN)]
    ticket = await start(office)
    wake = await _sign_in_wake(office, ticket)
    office.claude_login.save(_fake_token())

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=60))
    await office.scheduler.wait_idle(timeout=30)

    assert await office.wakes.sign_in_waits() == []  # TC-26
    assert len(runtime.specs) == 2


async def test_ac13_without_token_sign_in_hint_stays_login(office: Office, runtime: FakeRuntime) -> None:
    runtime.scripts += [_fails_with(NOT_LOGGED_IN)]

    ticket = await start(office)

    said = await comments(office, ticket.id)
    assert "`claude rồi gõ /login`" in said  # TC-27
    assert "claude setup-token" not in said


async def test_ac13_token_not_signed_in_before_run_names_setup_token(office: Office, cli: Cli) -> None:
    office.claude_login.save(_fake_token())
    cli.claude = SIGNED_OUT

    ticket = await start(office)

    assert "tạo token mới bằng `claude setup-token`" in await comments(office, ticket.id)


# ---- AC-14: a refused token keeps the office's config folder, the ticket keeps waiting ---------------------------------


async def test_ac14_refused_token_check_uses_office_config_dir_and_keeps_waiting(office: Office, runtime: FakeRuntime, cli: Cli) -> None:
    office.claude_login.save(_fake_token())
    runtime.scripts += [_fails_with(NOT_LOGGED_IN)]
    ticket = await start(office)
    wake = await _sign_in_wake(office, ticket)
    cli.claude = SIGNED_IN  # the CLI says it is signed in with the token the API refused

    await office.network_wait.poll(at(wake.payload["sign_in"]["since"]) + timedelta(seconds=60))

    assert cli.envs[-1]["CLAUDE_CONFIG_DIR"] == str(office.claude_login.config_dir)  # TC-32
    assert [w.id for w in await office.wakes.sign_in_waits()] == [wake.id]
    assert len(runtime.specs) == 1


async def test_ac14_check_without_token_uses_the_office_env(office: Office, cli: Cli) -> None:
    await office.preflight.check("Claude", now=1_797_730_000)

    assert cli.envs == [{}]
