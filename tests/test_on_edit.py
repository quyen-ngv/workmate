"""SELF-3: the project's `on_edit` command runs after each file the AI edits, and its failure goes back to the AI."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.ids import new_id
from minions.domain.run import Run, RunKind, TurnStatus
from minions.domain.work import ProjectAccess
from minions.engine.gate import OfficeGate
from minions.runtimes.base import GateDecision, GateResult, TurnSpec
from minions.runtimes.claude_sdk import ClaudeSdkRuntime
from minions.runtimes.kiro_acp import KiroAcpRuntime
from minions.services import checks, on_edit
from minions.services.checks import ProfileError, check_profile

from .fakes import FakeRuntime
from .seed import seed_db
from .test_build_env import HEADERS, client, login  # noqa: F401  (fixture re-export)
from .test_kiro import AGENT, spec_for

PY = sys.executable
FAIL = [PY, "-c", "import sys; print('E999 bad syntax in', sys.argv[1]); sys.exit(1)", "{file}"]
CLEAN = [PY, "-c", "import sys; sys.exit(0)", "{file}"]


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


class AllowGate(OfficeGate):
    """The real gate after a tool, with every call allowed before it (the policy is not under test here)."""

    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        return GateResult(GateDecision.ALLOW)


async def gate_with(office: Office, tmp_path: Path, profile: dict[str, Any] | None, *, on_ticket: bool = True) -> tuple[OfficeGate, Path]:
    folder = tmp_path / "repo"
    folder.mkdir(exist_ok=True)
    project = await office.projects.create("billing", path=str(folder), access=ProjectAccess.WORKTREE)
    if profile is not None:
        await office.projects.configure(project.id, profile=profile)
    ai = await office.ensure_ai()
    ticket = await office.tickets.create("build", assignee_actor_id=ai.id, project_id=project.id)
    run_id = new_id("run")
    await office.runs.start(Run(id=run_id, actor_id=ai.id, kind=RunKind.TICKET, ticket_id=ticket.id))
    position = await office.org.get_position(ai.position_id)
    gate = AllowGate(office, ai, position, run_id, folder, ticket_id=ticket.id if on_ticket else None, ticket_key=ticket.key)
    return gate, folder


async def hooks_of(office: Office, gate: OfficeGate) -> list[dict[str, Any]]:
    return [e for e in await office.runs.events(gate.run_id) if e["kind"] == "hook"]


# ---- AC-1, AC-2 ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Edit", {"file_path": "src/a.py"}),
        ("Write", {"file_path": "src/a.py"}),
        ("MultiEdit", {"file_path": "src/a.py"}),
        ("NotebookEdit", {"notebook_path": "src/a.py"}),
    ],
)
async def test_ac1_a_failing_command_gives_a_note_with_the_file_and_the_end_of_the_output(office, tmp_path, tool, args):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": FAIL})
    note = await gate.after_tool(tool, args, "ok")
    assert note is not None and "src/a.py" in note and "E999 bad syntax in src/a.py" in note
    [event] = await hooks_of(office, gate)
    assert event["payload"]["exit"] == 1 and event["payload"]["file"] == "src/a.py"


async def test_ac1_an_absolute_path_inside_the_worktree_is_shown_relative(office, tmp_path):
    gate, folder = await gate_with(office, tmp_path, {"on_edit": FAIL})
    note = await gate.after_tool("Edit", {"file_path": str(folder / "src" / "a.py")}, "ok")
    assert note is not None and "E999 bad syntax in src/a.py" in note


async def test_ac1_post_tool_use_puts_the_note_in_additional_context_after_the_command_guard_note(office, tmp_path):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": FAIL})

    class Guard:
        limit_s = 60

        def tool_ended(self, _id: str | None) -> str:
            return "GUARD NOTE"

        def unwrap(self, command: str) -> str:
            return command

    spec = TurnSpec(run_id=gate.run_id, prompt="x", cwd=Path.cwd(), system_prompt="s", model="sonnet", tools=["Edit"], command_guard=Guard())  # type: ignore[arg-type]
    post = ClaudeSdkRuntime()._options(spec, gate).hooks["PostToolUse"][0].hooks[0]
    out = await post({"tool_name": "Edit", "tool_input": {"file_path": "src/a.py"}, "tool_response": "ok"}, "t1", None)
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert context.startswith("GUARD NOTE\n\non_edit:") and "src/a.py" in context


async def test_ac2_a_clean_command_is_silent_and_leaves_one_hook_event(office, tmp_path):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": CLEAN})
    assert await gate.after_tool("Edit", {"file_path": "src/a.py"}, "ok") is None
    [event] = await hooks_of(office, gate)
    assert event["payload"]["exit"] == 0 and event["payload"]["name"] == "on_edit" and "ms" in event["payload"]
    spec = TurnSpec(run_id=gate.run_id, prompt="x", cwd=Path.cwd(), system_prompt="s", model="sonnet", tools=["Edit"])
    post = ClaudeSdkRuntime()._options(spec, gate).hooks["PostToolUse"][0].hooks[0]
    assert await post({"tool_name": "Edit", "tool_input": {"file_path": "src/b.py"}}, "t2", None) == {}


# ---- AC-3 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args", "profile"),
    [
        ("Edit", {"file_path": "a.py"}, {"test": ["x"]}),  # no on_edit
        ("Edit", {"file_path": "a.txt"}, {"on_edit": FAIL, "on_edit_files": ["**/*.py"]}),  # glob does not match
        ("Edit", {"file_path": "../outside.py"}, {"on_edit": FAIL}),  # leaves the worktree by ..
        ("Edit", {"file_path": "src/../../outside.py"}, {"on_edit": FAIL}),
        ("Read", {"file_path": "a.py"}, {"on_edit": FAIL}),
        ("Bash", {"command": "echo hi > a.py"}, {"on_edit": FAIL}),
        ("Edit", {}, {"on_edit": FAIL}),  # no path at all
    ],
)
async def test_ac3_no_command_runs_when_the_edit_is_not_to_be_checked(office, tmp_path, tool, args, profile):
    gate, _ = await gate_with(office, tmp_path, profile)
    assert await gate.after_tool(tool, args, "ok") is None
    assert await hooks_of(office, gate) == []


async def test_ac3_an_absolute_path_outside_the_worktree_is_not_checked(office, tmp_path):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": FAIL})
    assert await gate.after_tool("Write", {"file_path": str(tmp_path / "elsewhere.py")}, "ok") is None
    assert await hooks_of(office, gate) == []


async def test_ac3_a_run_that_belongs_to_no_ticket_runs_nothing(office, tmp_path):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": FAIL}, on_ticket=False)
    assert await gate.after_tool("Edit", {"file_path": "a.py"}, "ok") is None
    assert await hooks_of(office, gate) == []


def test_ac3_globs_star_stays_in_a_folder_and_double_star_crosses_folders():
    assert on_edit.matches(["src/**/*.py"], "src/a.py") and on_edit.matches(["src/**/*.py"], "src/x/y/a.py")
    assert not on_edit.matches(["src/*.py"], "src/x/a.py") and not on_edit.matches(["src/**/*.py"], "tests/a.py")
    assert on_edit.matches([], "anything.txt") and on_edit.matches(None, "anything.txt"), "empty = every file"


# ---- AC-4 ---------------------------------------------------------------------------------------------------


async def test_ac4_a_command_over_the_timeout_gives_no_note_a_warning_event_and_is_stopped(office, tmp_path):
    marker = tmp_path / "survived"
    sleeper = [PY, "-c", f"import time, pathlib; time.sleep(3); pathlib.Path({str(marker)!r}).write_text('x')", "{file}"]
    gate, _ = await gate_with(office, tmp_path, {"on_edit": sleeper, "timeouts": {"on_edit": 1}})
    assert await gate.after_tool("Edit", {"file_path": "a.py"}, "ok") is None
    [event] = await hooks_of(office, gate)
    assert event["payload"]["exit"] == 124 and event["payload"]["warning"]
    await asyncio.sleep(3.5)
    assert not marker.exists(), "the child process was killed"


async def test_ac4_a_program_that_does_not_exist_gives_no_note_and_does_not_raise(office, tmp_path):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": ["no-such-program-xyz", "{file}"]})
    assert await gate.after_tool("Edit", {"file_path": "a.py"}, "ok") is None
    [event] = await hooks_of(office, gate)
    assert event["payload"]["exit"] == 127 and event["payload"]["warning"]


async def test_ac4_an_error_inside_the_hook_never_leaves_after_tool(office, tmp_path, monkeypatch):
    gate, _ = await gate_with(office, tmp_path, {"on_edit": FAIL})

    async def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(on_edit, "run_argv", boom)
    assert await gate.after_tool("Edit", {"file_path": "a.py"}, "ok") is None
    [event] = await hooks_of(office, gate)
    assert event["payload"]["warning"] and event["payload"]["file"] == "a.py"


# ---- AC-5 ---------------------------------------------------------------------------------------------------


async def test_ac5_long_output_is_cut_to_the_limit_with_a_line_saying_how_much_and_a_secret_is_hidden(office, tmp_path):
    office.redact.register("s3cr3t-token-value")
    noisy = [PY, "-c", "print('s3cr3t-token-value ' + 'x' * 9900 + ' END'); import sys; sys.exit(1)", "{file}"]
    gate, _ = await gate_with(office, tmp_path, {"on_edit": noisy})
    note = await gate.after_tool("Edit", {"file_path": "a.py"}, "ok")
    assert note is not None and "s3cr3t-token-value" not in note
    shown = note.split("\n", 1)[1].rsplit("\n(đã cắt", 1)[0]
    assert len(shown) <= on_edit.NOTE_LIMIT and shown.endswith("END")
    assert "(đã cắt " in note and "ký tự đầu của output)" in note


async def test_ac5_secret_that_straddles_the_cut_is_hidden_before_cutting(office, tmp_path):
    office.redact.register("TOPSECRETVALUE")
    text = "TOPSECRETVALUE" + "y" * (on_edit.NOTE_LIMIT - 5)
    assert "TOPSECRET" not in on_edit.note_for(office, ["cmd"], "a.py", text)


def test_ac5_output_exactly_at_the_limit_has_no_cut_line(office):
    note = on_edit.note_for(office, ["cmd"], "a.py", "z" * on_edit.NOTE_LIMIT)
    assert "đã cắt" not in note and note.count("z") == on_edit.NOTE_LIMIT
    assert "đã cắt 1 ký tự" in on_edit.note_for(office, ["cmd"], "a.py", "z" * (on_edit.NOTE_LIMIT + 1))


# ---- AC-6 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "needle"),
    [
        ({"on_edit": "ruff check {file}"}, "on_edit"),
        ({"on_edit": []}, "on_edit"),
        ({"on_edit": ["ruff", "check"]}, "{file}"),
        ({"on_edit": ["ruff", 3, "{file}"]}, "on_edit"),
        ({"on_edit": ["ruff", "{file}"], "on_edit_files": "src/**"}, "on_edit_files"),
        ({"on_edit": ["ruff", "{file}"], "on_edit_files": [1]}, "on_edit_files"),
        ({"os": {"windows": {"on_edit": ["ruff", "check"]}}}, "{file}"),
    ],
)
def test_ac6_a_wrong_on_edit_is_refused_with_what_to_change(profile, needle):
    with pytest.raises(ProfileError) as refused:
        check_profile(profile)
    assert refused.value.code == 422 and needle in str(refused.value)


def test_ac6_a_valid_on_edit_is_accepted():
    check_profile({"on_edit": ["uv", "run", "ruff", "check", "{file}"], "on_edit_files": ["src/**/*.py"], "timeouts": {"on_edit": 5}})
    check_profile({"on_edit_files": []})


def test_ac6_the_project_form_answers_422_for_a_command_without_file_or_with_several_lines(client, tmp_path):  # noqa: F811
    login(client)
    folder = tmp_path / "billing"
    folder.mkdir()
    base = {"name": "billing", "path": str(folder)}
    for bad in ("ruff check", "ruff check {file}\nmypy {file}"):
        assert client.post("/api/setup/project", json={**base, "on_edit": bad}, headers=HEADERS).status_code == 422
    assert client.get("/api/setup").json()["projects"] == [], "nothing saved"


def test_ac10_the_project_form_saves_shows_and_clears_on_edit(client, tmp_path):  # noqa: F811
    login(client)
    folder = tmp_path / "billing"
    folder.mkdir()
    base = {"name": "billing", "path": str(folder)}
    sent = {**base, "on_edit": "uv run ruff check {file}", "on_edit_files": ["src/**/*.py", "tests/**/*.py"]}
    r = client.post("/api/setup/project", json=sent, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["project"]["profile"] == {"on_edit": ["uv", "run", "ruff", "check", "{file}"], "on_edit_files": ["src/**/*.py", "tests/**/*.py"]}
    shown = client.get("/api/setup").json()["projects"][0]
    assert shown["on_edit"] == "uv run ruff check {file}" and shown["on_edit_files"] == ["src/**/*.py", "tests/**/*.py"]
    kept = client.post("/api/setup/project", json={**base, "id": shown["id"]}, headers=HEADERS).json()["project"]["profile"]
    assert "on_edit" in kept, "a client that does not send the field keeps it"
    cleared = client.post("/api/setup/project", json={**base, "id": shown["id"], "on_edit": "", "on_edit_files": []}, headers=HEADERS)
    assert cleared.json()["project"]["profile"] == {}


# ---- AC-7, AC-8 ---------------------------------------------------------------------------------------------


async def test_ac7_a_file_name_with_a_space_is_one_argument(office, tmp_path):
    show = [PY, "-c", "import sys; print(len(sys.argv) - 1, repr(sys.argv[1])); sys.exit(1)", "{file}"]
    gate, _ = await gate_with(office, tmp_path, {"on_edit": show})
    note = await gate.after_tool("Edit", {"file_path": "src/my file.py"}, "ok")
    assert note is not None and "1 'src/my file.py'" in note


def test_ac7_the_placeholder_is_filled_in_one_argument_only(tmp_path):
    argv, relative = on_edit.edit_command({"on_edit": ["tool", "--in={file}", "{file}"]}, tmp_path, "Edit", {"file_path": "a b.py"})  # type: ignore[misc]
    assert relative == "a b.py" and argv == ["tool", "--in=a b.py", "{file}"]


def test_ac8_the_command_of_this_platform_overrides_the_default(tmp_path, monkeypatch):
    profile = {"on_edit": ["base", "{file}"], "os": {"windows": {"on_edit": ["win", "{file}"]}, "linux": {"on_edit": ["lin", "{file}"]}}}
    for platform, expected in (("windows", "win"), ("linux", "lin"), ("macos", "base")):
        monkeypatch.setattr(checks, "_platform_key", lambda platform=platform: platform)
        picked = on_edit.edit_command(profile, tmp_path, "Edit", {"file_path": "a.py"})
        assert picked is not None and picked[0][0] == expected


def test_on_edit_counts_as_a_project_command_for_the_policy():
    assert ["uv", "run", "ruff", "check", "{file}"] in checks.profile_commands({"on_edit": ["uv", "run", "ruff", "check", "{file}"]})


# ---- AC-9 ---------------------------------------------------------------------------------------------------


async def test_ac9_kiro_still_runs_the_command_and_records_the_event_and_the_write_succeeds(office, tmp_path):
    gate, folder = await gate_with(office, tmp_path, {"on_edit": FAIL, "on_edit_files": ["*.md"]})
    (folder / "notes.md").write_text("ghi chú", encoding="utf-8")
    spec = spec_for(folder, "Làm AO-1", comments=[])
    events: list[tuple[str, dict[str, Any]]] = []

    async def sink(kind: str, data: dict[str, Any]) -> None:
        events.append((kind, data))

    result = await KiroAcpRuntime(command=AGENT).run_turn(spec, gate, sink)
    assert result.status == TurnStatus.COMPLETED, result.error
    assert (folder / "out.md").exists(), "on_write answered {} and the file was written"
    [event] = await hooks_of(office, gate)
    assert event["payload"]["file"] == "out.md" and event["payload"]["exit"] == 1
