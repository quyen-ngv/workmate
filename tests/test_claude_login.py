"""The office signs Claude in with its own token and config folder when one is saved (AO-98)."""

from __future__ import annotations

import re
import secrets
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.org import Position, PositionPolicy
from mimions.runtimes.base import TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime
from mimions.security.policy import Decision, PolicyEngine, ToolCallContext
from mimions.security.redact import Redactor
from mimions.services.claude_login import ClaudeLogin
from mimions.services.review import _ReadOnlyGate

from .fakes import FakeRuntime


@pytest.fixture
def login(tmp_path: Path) -> ClaudeLogin:
    return ClaudeLogin(tmp_path / "home", Redactor())


def _fake_token() -> str:
    return f"sk-ant-oat01-{secrets.token_urlsafe(32)}"


def _spec(**more: object) -> TurnSpec:
    return TurnSpec(run_id="run_t", prompt="Làm AO-98", cwd=Path.cwd(), system_prompt="Bạn là Mimions", model="sonnet", tools=["Read"], coding_preset=True, **more)


def _env(login: ClaudeLogin, spec: TurnSpec | None = None) -> dict[str, str]:
    return ClaudeSdkRuntime(login_env=login.env)._options(spec or _spec(), _ReadOnlyGate(Path.cwd())).env


# ---- AC-1: no token → the office sets neither variable ---------------------------------------------------------------


def test_ac1_without_token_env_has_no_config_dir_or_token(login: ClaudeLogin) -> None:
    env = _env(login)

    assert "CLAUDE_CONFIG_DIR" not in env  # TC-1
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"


@pytest.mark.parametrize("content", ["", "  \n\t "])
def test_ac1_blank_token_file_counts_as_no_token(login: ClaudeLogin, content: str) -> None:
    login.token_path.parent.mkdir(parents=True)
    login.token_path.write_text(content, encoding="utf-8")

    env = _env(login)

    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env  # TC-2


# ---- AC-2: a saved token → token and the office's config folder ---------------------------------------------------------


def test_ac2_saved_token_goes_to_env_with_office_config_dir(login: ClaudeLogin, tmp_path: Path) -> None:
    token = _fake_token()
    login.save(token)

    env = _env(login)

    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == token  # TC-3
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "home" / "claude-config")


def test_ac2_saved_token_turns_subprocess_env_scrub_on(login: ClaudeLogin) -> None:
    login.save(_fake_token())

    env = _env(login)

    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"  # CD-2


def test_ac2_token_saved_between_two_runs_applies_to_the_second(login: ClaudeLogin) -> None:
    runtime = ClaudeSdkRuntime(login_env=login.env)
    before = runtime._options(_spec(), _ReadOnlyGate(Path.cwd())).env
    token = _fake_token()
    login.save(token)

    after = runtime._options(_spec(), _ReadOnlyGate(Path.cwd())).env

    assert "CLAUDE_CODE_OAUTH_TOKEN" not in before  # TC-4
    assert after["CLAUDE_CODE_OAUTH_TOKEN"] == token


def test_ac2_saving_blank_token_is_refused(login: ClaudeLogin) -> None:
    with pytest.raises(ValueError, match="token is empty"):
        login.save("   ")


# ---- AC-3: the office's values win over the spec's ----------------------------------------------------------------------


def test_ac3_spec_config_dir_and_token_lose_to_office_values(login: ClaudeLogin, tmp_path: Path) -> None:
    token = _fake_token()
    login.save(token)
    spec = _spec(env={"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-khac", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0"})

    env = _env(login, spec)

    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "home" / "claude-config")  # TC-5
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == token
    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"


def test_ac3_spec_config_dir_kept_without_token(login: ClaudeLogin, tmp_path: Path) -> None:
    spec = _spec(env={"CLAUDE_CONFIG_DIR": str(tmp_path / "rieng")})

    env = _env(login, spec)

    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "rieng")  # TC-6


# ---- AC-11: removing the token → runs as without one ---------------------------------------------------------------------


def test_ac11_cleared_token_removes_file_and_env(login: ClaudeLogin) -> None:
    login.save(_fake_token())

    login.clear()

    assert not login.token_path.exists()  # TC-20
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in _env(login)


def test_ac11_clearing_without_token_does_nothing(login: ClaudeLogin) -> None:
    login.clear()

    assert login.token() is None  # TC-21


# ---- AC-14: a refused token never falls back to ~/.claude -------------------------------------------------------------


def test_ac14_refused_token_still_runs_with_office_config_dir(login: ClaudeLogin, tmp_path: Path) -> None:
    token = _fake_token()
    login.save(token)
    login.mark_refused()

    env = _env(login)

    assert login.refused() is True  # TC-28
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "home" / "claude-config")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == token


def test_ac14_new_token_after_refusal_is_no_longer_refused(login: ClaudeLogin) -> None:
    login.save(_fake_token())
    login.mark_refused()

    login.save(_fake_token())

    assert login.refused() is False


# ---- CD-2: the AI never reads or writes the office's Claude config folder -----------------------------------------------


@pytest.fixture
def office_policy(tmp_path: Path) -> tuple[PolicyEngine, Path, Path]:
    office = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    workspace = tmp_path / "ws" / "AO-98"
    workspace.mkdir(parents=True)
    return office.policy, office.claude_login.config_dir, workspace.resolve()


def _ctx(workspace: Path) -> ToolCallContext:
    return ToolCallContext(position=Position(id="p", name="dev", title="Dev", policy=PositionPolicy()), workspace=workspace)


@pytest.mark.parametrize(("tool", "key"), [("Read", "file_path"), ("Write", "file_path"), ("Grep", "path")])
def test_cd2_file_tools_on_office_claude_config_are_denied(office_policy, tool: str, key: str) -> None:
    policy, config_dir, workspace = office_policy

    verdict = policy.decide(tool, {key: str(config_dir / ".credentials.json")}, _ctx(workspace))

    assert verdict.decision == Decision.DENY


def test_cd2_shell_reading_office_claude_config_is_denied(office_policy) -> None:
    policy, config_dir, workspace = office_policy

    verdict = policy.decide("Bash", {"command": f"cat {config_dir.as_posix()}/.credentials.json"}, _ctx(workspace))

    assert verdict.decision == Decision.DENY


def test_cd2_own_tool_result_in_office_claude_config_is_readable(office_policy) -> None:
    policy, config_dir, workspace = office_policy
    session = config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace)) / "5505db44-a7e6"

    verdict = policy.decide("Read", {"file_path": str(session / "tool-results" / "toolu_016quwgEYnX2w.txt")}, _ctx(workspace))

    assert verdict.decision == Decision.ALLOW


def test_cd2_session_transcript_in_office_claude_config_is_denied(office_policy) -> None:
    policy, config_dir, workspace = office_policy
    transcript = config_dir / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace)) / "5505db44-a7e6.jsonl"

    verdict = policy.decide("Read", {"file_path": str(transcript)}, _ctx(workspace))

    assert verdict.decision == Decision.DENY
