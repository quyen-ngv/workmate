"""Every Claude run of the office starts the CLI with its auto-memory and CLAUDE.md files off (AO-95)."""

from pathlib import Path

from minions.engine.command_guard import CommandGuard
from minions.runtimes.base import TurnSpec
from minions.runtimes.claude_sdk import ClaudeSdkRuntime
from minions.services.review import _ReadOnlyGate

REVIEW_SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}}}


def _env(spec: TurnSpec) -> dict[str, str]:
    return ClaudeSdkRuntime()._options(spec, _ReadOnlyGate(Path.cwd())).env


def _ticket_spec(**more: object) -> TurnSpec:
    return TurnSpec(run_id="run_t", prompt="Làm AO-95", cwd=Path.cwd(), system_prompt="Bạn là Minions", model="sonnet", tools=["Read"], coding_preset=True, **more)


def test_ac1_ticket_run_turns_auto_memory_off() -> None:
    env = _env(_ticket_spec())

    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"  # TC-1


def test_ac1_reviewer_run_turns_auto_memory_off() -> None:
    spec = TurnSpec(run_id="run_r", prompt="Duyệt diff", cwd=Path.cwd(), system_prompt="Bạn là người duyệt", model="sonnet", tools=["Read"], output_schema=REVIEW_SCHEMA)

    env = _env(spec)

    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"  # TC-2


def test_ac1_run_with_bash_limit_turns_auto_memory_off_and_keeps_bash_timeout(tmp_path: Path) -> None:
    guard = CommandGuard("run_b", 900, tmp_path / "cmd")

    env = _env(_ticket_spec(command_guard=guard))

    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"  # TC-3
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == "960000"


def test_ac2_ticket_run_turns_claude_md_files_off() -> None:
    env = _env(_ticket_spec())

    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"  # TC-4


def test_ac2_run_with_its_own_env_keeps_it_beside_the_flag() -> None:
    env = _env(_ticket_spec(env={"ANTHROPIC_BASE_URL": "https://llm-proxy.congty.vn"}))

    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"  # TC-5
    assert env["ANTHROPIC_BASE_URL"] == "https://llm-proxy.congty.vn"


def test_ac3_spec_setting_auto_memory_off_itself_still_sends_1() -> None:
    env = _env(_ticket_spec(env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}))

    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"  # TC-13


def test_ac3_spec_turning_auto_memory_back_on_still_sends_1() -> None:
    env = _env(_ticket_spec(env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"}))

    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"  # TC-6


def test_ac3_spec_emptying_claude_md_flag_still_sends_1() -> None:
    env = _env(_ticket_spec(env={"CLAUDE_CODE_DISABLE_CLAUDE_MDS": ""}))

    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"  # TC-7
