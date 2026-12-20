"""The project's `on_edit` command: a quick check the office runs after the AI edits a file, so a mistake comes back
in the same turn instead of at the end of the build stage (`repo:lint`)."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from minions.services.checks import command_list, project_env, run_argv

if TYPE_CHECKING:
    from minions.app import Office
    from minions.domain.work import Project

log = logging.getLogger(__name__)

EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
FILE_TOOLS = ("Read", *EDIT_TOOLS)  # the tools that give the AI a rule scoped to the file (AO-34)
DEFAULT_TIMEOUT_S = 20.0
NOTE_LIMIT = 1500  # characters of the command's output that reach the AI
PLACEHOLDER = "{file}"


def edited_file(tool: str, args: dict[str, Any]) -> str | None:
    """The path an editing tool was given, as the AI wrote it (None for any other tool)."""
    return touched_file(tool, args) if tool in EDIT_TOOLS else None


def touched_file(tool: str, args: dict[str, Any]) -> str | None:
    """The path a tool that reads or edits one file was given, as the AI wrote it (None for any other tool)."""
    if tool not in FILE_TOOLS:
        return None
    value = args.get("notebook_path") if tool == "NotebookEdit" else args.get("file_path")
    return value if isinstance(value, str) and value.strip() else None


def relative_in(workspace: Path, path: str) -> str | None:
    """`path` relative to the workspace with `/`, or None when it points outside it (`..`, another drive, a symlink out)."""
    root = workspace.resolve()
    target = Path(path)
    try:
        inside = (target if target.is_absolute() else root / target).resolve().relative_to(root)
    except (OSError, ValueError):
        return None
    return inside.as_posix() if inside.parts else None


def _glob_regex(glob: str) -> re.Pattern[str]:
    """`*` stays inside a folder, `**` crosses folders, `**/` may be empty (src/**/*.py matches src/a.py)."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    return re.compile(out)


def matches(patterns: Any, relative: str) -> bool:
    """No pattern = every file."""
    if not isinstance(patterns, list) or not patterns:
        return True
    return any(_glob_regex(str(p).replace("\\", "/")).fullmatch(relative) for p in patterns if str(p).strip())


def edit_command(profile: dict[str, Any], workspace: Path, tool: str, args: dict[str, Any]) -> tuple[list[str], str] | None:
    """(argv with `{file}` filled in, file relative to the workspace) when this edit is to be checked, else None."""
    path = edited_file(tool, args)
    if path is None:
        return None
    template = next((a for a in command_list(profile, "on_edit") if any(PLACEHOLDER in part for part in a)), None)
    if template is None:
        return None
    relative = relative_in(workspace, path)
    if relative is None or not matches(profile.get("on_edit_files"), relative):
        return None
    # exactly one place gets the path: one argument stays one argument, a name with spaces is not split
    done = False
    argv = []
    for part in template:
        if not done and PLACEHOLDER in part:
            part, done = part.replace(PLACEHOLDER, relative, 1), True
        argv.append(part)
    return argv, relative


def note_for(office: Office, argv: list[str], relative: str, output: str) -> str:
    """What the AI is told when the command failed: the file and the end of the output, hidden secrets, with how much was cut."""
    text = office.redact(output).strip()
    cut = len(text) - NOTE_LIMIT
    shown = text[-NOTE_LIMIT:] if cut > 0 else text
    command = office.redact(" ".join(argv))
    note = f"on_edit: `{command[:200]}` báo lỗi ở {relative}\n{shown}"
    if cut > 0:
        note += f"\n(đã cắt {cut} ký tự đầu của output)"
    return note


async def run_on_edit(
    office: Office, run_id: str, project: Project | None, workspace: Path, tool: str, args: dict[str, Any]
) -> str | None:
    """Run the project's on_edit command for this edit. Returns the note for the AI when the command failed, else None;
    a command that times out or cannot start only leaves a warning event. Never raises."""
    if project is None:
        return None
    try:
        picked = edit_command(project.profile or {}, workspace, tool, args)
        if picked is None:
            return None
        argv, relative = picked
        configured = (project.profile or {}).get("timeouts")
        seconds = configured.get("on_edit") if isinstance(configured, dict) else None
        timeout = float(seconds) if isinstance(seconds, int | float) and not isinstance(seconds, bool) and seconds > 0 else DEFAULT_TIMEOUT_S
        code, output, took = await run_argv(argv, workspace, timeout=timeout, env=project_env(office, project))
        event: dict[str, Any] = {"name": "on_edit", "file": relative, "exit": code, "ms": int(took * 1000)}
        if code in (124, 127):
            event["warning"] = office.redact(output)[:200]  # the command, not the code, is at fault: only people hear of it
            await office.runs.event(run_id, "hook", event)
            return None
        await office.runs.event(run_id, "hook", event)
        return note_for(office, argv, relative, output) if code != 0 else None
    except Exception:  # a check of ours must never break the AI's turn
        log.warning("on_edit failed for %s", tool, exc_info=True)
        try:
            file = edited_file(tool, args)
            relative = relative_in(workspace, file) if file else None
            await office.runs.event(run_id, "hook", {"name": "on_edit", "file": relative or file or "", "exit": 127, "ms": 0, "warning": "lỗi nội bộ khi chạy hook"})
        except Exception:
            log.debug("could not record the on_edit warning", exc_info=True)
        return None
