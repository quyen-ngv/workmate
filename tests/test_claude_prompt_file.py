"""A long system prompt reaches the Claude CLI through a file, not the command line (WinError 206 on Windows)."""

from pathlib import Path

from mimions.runtimes.base import TurnSpec
from mimions.runtimes.claude_sdk import PROMPT_ARG_LIMIT, ClaudeSdkRuntime, _prompt_file
from mimions.services.review import _ReadOnlyGate


def _spec(system_prompt: str, *, coding_preset: bool) -> TurnSpec:
    return TurnSpec(run_id="r1", prompt="p", cwd=Path.cwd(), system_prompt=system_prompt, model="m", tools=["Read"], coding_preset=coding_preset)


def test_short_prompt_stays_on_the_command_line() -> None:
    assert _prompt_file("x" * PROMPT_ARG_LIMIT) is None
    options = ClaudeSdkRuntime()._options(_spec("short", coding_preset=True), _ReadOnlyGate(Path.cwd()))
    assert options.system_prompt == {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True, "append": "short"}
    assert options.extra_args == {}


def test_long_prompt_goes_through_a_file() -> None:
    text = "Tìm hiểu " * PROMPT_ARG_LIMIT
    path = _prompt_file(text)
    assert path is not None
    try:
        assert path.read_text(encoding="utf-8") == text
        gate = _ReadOnlyGate(Path.cwd())
        coding = ClaudeSdkRuntime()._options(_spec(text, coding_preset=True), gate, path)
        assert coding.system_prompt == {"type": "preset", "preset": "claude_code", "exclude_dynamic_sections": True}
        assert coding.extra_args == {"append-system-prompt-file": str(path)}
        plain = ClaudeSdkRuntime()._options(_spec(text, coding_preset=False), gate, path)
        assert plain.system_prompt == {"type": "file", "path": str(path)}
        assert plain.extra_args == {}
    finally:
        path.unlink(missing_ok=True)


def test_ao77_ac5_short_preset_prompt_excludes_dynamic_sections() -> None:
    options = ClaudeSdkRuntime()._options(_spec("Bạn là Mimions", coding_preset=True), _ReadOnlyGate(Path.cwd()))

    assert options.system_prompt["exclude_dynamic_sections"] is True  # TC-8
    assert options.system_prompt["append"] == "Bạn là Mimions"


def test_ao77_ac5_prompt_of_8001_chars_through_a_file_still_excludes_dynamic_sections() -> None:
    text = "x" * (PROMPT_ARG_LIMIT + 1)
    path = _prompt_file(text)
    assert path is not None
    try:
        options = ClaudeSdkRuntime()._options(_spec(text, coding_preset=True), _ReadOnlyGate(Path.cwd()), path)
    finally:
        path.unlink(missing_ok=True)

    assert options.system_prompt["exclude_dynamic_sections"] is True  # TC-9
    assert options.extra_args == {"append-system-prompt-file": str(path)}


def test_ao77_ac5_prompt_without_preset_has_no_dynamic_sections_flag() -> None:
    options = ClaudeSdkRuntime()._options(_spec("Bạn là người duyệt", coding_preset=False), _ReadOnlyGate(Path.cwd()))

    assert options.system_prompt == "Bạn là người duyệt"  # TC-10
