"""AO-76 BR-3: the long output of a shell command is cut before it reaches the model — the last lines and the error
lines stay, the full output goes to a file of the ticket's temp folder."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from minions.runtimes.base import GateDecision, GateResult, TurnSpec
from minions.runtimes.claude_sdk import ClaudeSdkRuntime

TRACEBACK = "Traceback (most recent call last):"


class Gate:
    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


async def post_tool_use(cwd: Path, tool: str, response: Any, call_id: str = "toolu_01") -> dict[str, Any]:
    spec = TurnSpec(run_id="run-1", prompt="x", cwd=cwd, system_prompt="s", model="claude-opus-5-5", tools=[tool])
    hook = ClaudeSdkRuntime()._options(spec, Gate()).hooks["PostToolUse"][0].hooks[0]
    return await hook({"tool_name": tool, "tool_input": {"command": "uv run pytest"}, "tool_response": response}, call_id, None)


def bash(stdout: str) -> dict[str, Any]:
    return {"stdout": stdout, "stderr": "", "interrupted": False}


def numbered(count: int) -> list[str]:
    return [f"tests/test_cart.py::test_total_{n} PASSED" for n in range(1, count + 1)]


def full_path(text: str) -> Path:
    return Path(re.search(r"Bản đầy đủ: (\S+)", text).group(1))


def updated(out: dict[str, Any]) -> Any:
    return out["hookSpecificOutput"]["updatedToolOutput"]


async def thousand_lines_with_a_traceback(tmp_path: Path) -> dict[str, Any]:
    lines = numbered(1000)
    lines[9] = TRACEBACK
    return await post_tool_use(tmp_path, "Bash", bash("\n".join(lines)))


async def test_ac9_long_bash_output_keeps_the_last_150_lines(tmp_path: Path) -> None:
    out = await thousand_lines_with_a_traceback(tmp_path)

    stdout = updated(out)["stdout"]

    assert stdout.endswith("\n".join(numbered(1000)[850:]))
    assert numbered(1000)[849] not in stdout.splitlines()


async def test_ac9_long_bash_output_keeps_the_error_line_of_the_cut_part(tmp_path: Path) -> None:
    out = await thousand_lines_with_a_traceback(tmp_path)

    stdout = updated(out)["stdout"]

    assert TRACEBACK in stdout.splitlines()


async def test_ac9_long_bash_output_keeps_the_other_keys_of_the_output(tmp_path: Path) -> None:
    out = await thousand_lines_with_a_traceback(tmp_path)

    kept = updated(out)

    assert (kept["stderr"], kept["interrupted"]) == ("", False)


async def test_ac9_full_output_is_written_to_the_ticket_temp_folder(tmp_path: Path) -> None:
    out = await thousand_lines_with_a_traceback(tmp_path)

    path = full_path(updated(out)["stdout"])

    assert path.parent == tmp_path / ".ao-tmp"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1000


async def test_ac9_error_lines_of_the_cut_part_are_at_most_50(tmp_path: Path) -> None:
    lines = numbered(1000)
    lines[100:180] = [f"FAILED tests/test_cart.py::test_discount_{n} - AssertionError" for n in range(80)]
    out = await post_tool_use(tmp_path, "Bash", bash("\n".join(lines)))

    stdout = updated(out)["stdout"]

    assert sum("FAILED tests/test_cart.py::test_discount_" in line for line in stdout.splitlines()) == 50


async def test_ac9_long_stderr_is_cut_apart_from_stdout(tmp_path: Path) -> None:
    response = {"stdout": "3 passed", "stderr": "\n".join(numbered(1000)), "interrupted": False}

    out = await post_tool_use(tmp_path, "Bash", response)

    kept = updated(out)
    assert (kept["stdout"], full_path(kept["stderr"]).name) == ("3 passed", "output-toolu_01-stderr.txt")


async def test_ac10_powershell_output_of_few_long_lines_is_cut(tmp_path: Path) -> None:
    text = "\n".join("x" * 599 for _ in range(50))  # 50 lines, 29,999 characters

    out = await post_tool_use(tmp_path, "PowerShell", text)

    kept = updated(out)
    assert full_path(kept).read_text(encoding="utf-8") == text
    assert len(kept.split("dòng cuối:]\n", 1)[1]) <= 20_000


@pytest.mark.parametrize(("size", "cut"), [(20_000, False), (20_001, True)])
async def test_ac10_output_is_cut_past_20000_characters(tmp_path: Path, size: int, cut: bool) -> None:
    text = "\n".join(["y" * 399] * 49 + ["y" * (size - 49 * 400)])

    out = await post_tool_use(tmp_path, "PowerShell", text)

    assert ("updatedToolOutput" in out.get("hookSpecificOutput", {})) is cut


async def test_ac11_short_output_is_left_as_it_is(tmp_path: Path) -> None:
    out = await post_tool_use(tmp_path, "Bash", bash("\n".join(numbered(30))))

    assert out == {}


async def test_ac11_output_of_200_lines_under_20000_characters_is_left_as_it_is(tmp_path: Path) -> None:
    out = await post_tool_use(tmp_path, "Bash", bash("\n".join(["z" * 99] * 199 + ["z" * 99])))

    assert out == {}


async def test_ac11_output_of_201_short_lines_is_cut(tmp_path: Path) -> None:
    out = await post_tool_use(tmp_path, "Bash", bash("\n".join(["ok"] * 201)))

    assert "Bản đầy đủ:" in updated(out)["stdout"]


async def test_ac11_long_output_of_a_tool_other_than_a_shell_is_left_as_it_is(tmp_path: Path) -> None:
    out = await post_tool_use(tmp_path, "Read", "\n".join(numbered(1000)))

    assert out == {}
