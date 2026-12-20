"""AO-101: the office signs the Claude CLI in with an Anthropic API key of its own (R-2): saved in <data>/secrets, given
to the CLI as ANTHROPIC_API_KEY with the office's config folder, winning over a saved token, never returned by the API
and masked wherever a run writes it (R-4, CD-1)."""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.security.redact import MASK, Redactor
from mimions.services.claude_login import ClaudeLogin

from .fakes import FakeRuntime
from .test_claude_login import _env, _fake_token
from .test_claude_token_wait import _fails_with, cli, office, runtime  # noqa: F401
from .test_network_wait import comments, start
from .test_preflight import Cli
from .test_web import HEADERS, client, login  # noqa: F401


def _fake_key() -> str:
    return f"khoa-gia-{secrets.token_urlsafe(32)}"


@pytest.fixture
def claude(tmp_path: Path) -> ClaudeLogin:
    return ClaudeLogin(tmp_path / "home", Redactor())


def sign_in_env(env: dict[str, str]) -> dict[str, str]:
    names = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB")
    return {name: env[name] for name in names if name in env}


# ---- AC-4: the key goes to the CLI with the office's config folder, over a token -----------------------------------


def test_ao101_ac4_saved_key_goes_to_env_with_office_config_dir_and_scrub(claude: ClaudeLogin, tmp_path: Path) -> None:
    key = _fake_key()
    claude.save_api_key(key)

    env = sign_in_env(_env(claude))

    assert env == {"ANTHROPIC_API_KEY": key, "CLAUDE_CONFIG_DIR": str(tmp_path / "home" / "claude-config"), "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}  # TC-11


@pytest.mark.parametrize(
    ("with_token", "with_key", "expected"),
    [(False, False, []), (True, False, ["CLAUDE_CODE_OAUTH_TOKEN"]), (False, True, ["ANTHROPIC_API_KEY"]), (True, True, ["ANTHROPIC_API_KEY"])],
    ids=["nothing", "token", "key", "token_and_key"],
)
def test_ao101_ac4_sign_in_variable_by_what_is_saved(claude: ClaudeLogin, with_token: bool, with_key: bool, expected: list[str]) -> None:
    if with_token:
        claude.save(_fake_token())
    if with_key:
        claude.save_api_key(_fake_key())

    env = _env(claude)

    assert [name for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") if name in env] == expected  # TC-12


def test_ao101_ac4_removed_key_gives_the_next_run_the_token_again(claude: ClaudeLogin) -> None:
    token = _fake_token()
    claude.save(token)
    claude.save_api_key(_fake_key())

    claude.clear_api_key()

    env = _env(claude)
    assert (env.get("CLAUDE_CODE_OAUTH_TOKEN"), "ANTHROPIC_API_KEY" in env) == (token, False)  # TC-14


def test_ao101_ac4_removed_key_without_token_runs_as_before(claude: ClaudeLogin) -> None:
    claude.save_api_key(_fake_key())

    claude.clear_api_key()

    assert claude.env() == {}  # TC-14


async def test_ao101_ac4_saved_key_skips_the_auth_status_check(office: Office, cli: Cli) -> None:  # noqa: F811
    office.claude_login.save_api_key(_fake_key())

    await office.preflight.check("Claude", now=1_797_730_000)

    assert cli.asked == []


# ---- AC-5: the key never shows in a run, a comment or the API ------------------------------------------------------


async def test_ao101_ac5_run_error_echoing_the_key_is_masked_in_run_events_and_comment(office: Office, runtime: FakeRuntime) -> None:  # noqa: F811
    key = _fake_key()
    office.claude_login.save_api_key(key)
    runtime.scripts += [_fails_with(f"Error: spawn failed, env ANTHROPIC_API_KEY={key}")]

    ticket = await start(office)

    [run] = await office.runs.for_ticket(ticket.id)
    events = " ".join(e["payload_json"] for e in await office.db.fetchall("SELECT payload_json FROM run_events WHERE run_id = ?", (run.id,)))
    stored = f"{run.error}\n{events}\n{await comments(office, ticket.id)}"
    assert (key in stored, MASK in (run.error or "")) == (False, True)  # TC-16


def test_ao101_ac5_setup_says_only_that_a_key_is_saved(client, tmp_path) -> None:  # noqa: F811
    login(client)
    key = _fake_key()
    client.post("/api/setup/claude-api-key", json={"api_key": key}, headers=HEADERS)

    response = client.get("/api/setup")

    assert (response.json()["connections"]["claude_api_key"], key in response.text) == ({"configured": True}, False)  # TC-17


# ---- AC-11: the Claude card saves and removes the key --------------------------------------------------------------


def test_ao101_ac11_key_saved_then_removed_reads_configured_then_not(client, tmp_path) -> None:  # noqa: F811
    login(client)

    saved = client.post("/api/setup/claude-api-key", json={"api_key": _fake_key()}, headers=HEADERS).json()
    removed = client.post("/api/setup/claude-api-key/off", headers=HEADERS).json()

    configured = client.get("/api/setup").json()["connections"]["claude_api_key"]
    assert (saved, removed, configured) == ({"ok": True, "configured": True}, {"ok": True, "configured": False}, {"configured": False})  # TC-32


def test_ao101_ac11_key_saved_in_the_secrets_folder(client, tmp_path) -> None:  # noqa: F811
    login(client)
    key = _fake_key()

    client.post("/api/setup/claude-api-key", json={"api_key": f"  {key}\n"}, headers=HEADERS)

    assert (tmp_path / "home" / "secrets" / "anthropic_api_key").read_text(encoding="utf-8") == key


def test_ao101_ac11_blank_key_is_refused_while_the_saved_one_stays(client, tmp_path) -> None:  # noqa: F811
    login(client)
    key = _fake_key()
    client.post("/api/setup/claude-api-key", json={"api_key": key}, headers=HEADERS)

    response = client.post("/api/setup/claude-api-key", json={"api_key": "   "}, headers=HEADERS)

    kept = (tmp_path / "home" / "secrets" / "anthropic_api_key").read_text(encoding="utf-8")
    assert (response.status_code, kept, client.get("/api/setup").json()["connections"]["claude_api_key"]) == (422, key, {"configured": True})  # TC-13
