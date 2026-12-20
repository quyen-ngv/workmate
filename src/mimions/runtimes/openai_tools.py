"""The coding tools of the OpenAI compatible runtime (AO-69 Q1): Read, Write, Edit, Bash, Glob and Grep, named and shaped
like Claude's so the office's policy, rules, run statistics and activity view read them the same way.

The runtime passes every call through the run's gate first, with the arguments `gate_args` gives: a path is made
absolute here, so the gate decides on exactly the file the tool then touches. The tools also keep to the ticket's
workspace on their own: a file is written only inside it and read inside it or a folder the run may read.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from mimions.proctree import kill_tree
from mimions.tools.registry import ToolError

from .base import TurnSpec

READ_LINES = 2000
LINE_CHARS = 2000
BASH_OUTPUT_CHARS = 30_000  # the end is kept: errors are there
KILL_WAIT_S = 5.0
GLOB_RESULTS = 500
GREP_MATCHES = 200
GREP_FILE_BYTES = 2 * 1024 * 1024
SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__"})

_PATH = {"type": "string", "description": "Absolute path, or relative to the working directory"}
SCHEMAS: dict[str, dict[str, Any]] = {
    "Read": {
        "description": "Read a text file. Lines are numbered from 1; use offset and limit for a part of a long file.",
        "parameters": {
            "type": "object",
            "properties": {"file_path": _PATH, "offset": {"type": "integer", "description": "First line (1-based)"}, "limit": {"type": "integer"}},
            "required": ["file_path"],
        },
    },
    "Write": {
        "description": "Create a file or replace its whole content.",
        "parameters": {"type": "object", "properties": {"file_path": _PATH, "content": {"type": "string"}}, "required": ["file_path", "content"]},
    },
    "Edit": {
        "description": "Replace old_string by new_string in a file. old_string must appear exactly once unless replace_all is true.",
        "parameters": {
            "type": "object",
            "properties": {"file_path": _PATH, "old_string": {"type": "string"}, "new_string": {"type": "string"}, "replace_all": {"type": "boolean"}},
            "required": ["file_path", "old_string", "new_string"],
        },
    },
    "Bash": {
        "description": "Run a shell command in the working directory and return its output and exit code.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    },
    "Glob": {
        "description": "List files matching a glob pattern such as **/*.py, under path (default: the working directory).",
        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": _PATH}, "required": ["pattern"]},
    },
    "Grep": {
        "description": "Search file contents with a regular expression; returns path:line:text. glob limits the files, e.g. *.py.",
        "parameters": {
            "type": "object",
            "properties": {"pattern": {"type": "string"}, "path": _PATH, "glob": {"type": "string"}},
            "required": ["pattern"],
        },
    },
}
TOOL_NAMES = tuple(SCHEMAS)
WRITE_TOOLS = frozenset({"Write", "Edit"})


class CodingTools:
    """The six tools of one turn, bound to its working directory."""

    def __init__(self, spec: TurnSpec) -> None:
        self.cwd = spec.cwd.resolve()
        self.read_dirs = [d.resolve() for d in spec.add_dirs]
        self.env = {**os.environ, **spec.env}
        self.guard = spec.command_guard
        self.run_id = spec.run_id
        self.names = [name for name in TOOL_NAMES if name in spec.tools]

    def definitions(self) -> list[dict[str, Any]]:
        """The offered tools in the Chat Completions `tools` format."""
        return [{"type": "function", "function": {"name": name, **SCHEMAS[name]}} for name in self.names]

    def gate_args(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """The call's arguments with its path made absolute: what the gate decides on and the tool then uses."""
        if name in ("Read", "Write", "Edit"):
            return {**args, "file_path": str(self._resolve(str(args.get("file_path") or "")))}
        if name in ("Glob", "Grep"):
            return {**args, "path": str(self._resolve(str(args.get("path") or ".")))}
        return dict(args)

    async def run(self, name: str, args: dict[str, Any], call_id: str) -> str:
        """Run a call the gate allowed, with the arguments of `gate_args`. Raises ToolError."""
        if name == "Bash":
            return await self._bash(str(args.get("command") or ""), call_id)
        if name == "Read":
            return await asyncio.to_thread(self._read, args)
        if name == "Write":
            return await asyncio.to_thread(self._write, args)
        if name == "Edit":
            return await asyncio.to_thread(self._edit, args)
        if name == "Glob":
            return await asyncio.to_thread(self._glob, args)
        if name == "Grep":
            return await asyncio.to_thread(self._grep, args)
        raise ToolError(f"There is no tool {name}")

    # ---- paths ----------------------------------------------------------------------------------------------

    def _resolve(self, raw: str) -> Path:
        path = Path(raw)
        return (path if path.is_absolute() else self.cwd / path).resolve()

    def _inside(self, raw: str, *, write: bool) -> Path:
        path = self._resolve(raw)
        allowed = [self.cwd] if write else [self.cwd, *self.read_dirs]
        if not any(path.is_relative_to(folder) for folder in allowed):
            raise ToolError(f"{path} is outside this ticket's workspace")
        return path

    # ---- files ----------------------------------------------------------------------------------------------

    def _read(self, args: dict[str, Any]) -> str:
        path = self._inside(str(args.get("file_path") or ""), write=False)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            raise ToolError(f"Cannot read {path}: {exc.strerror or exc}") from exc
        start = max(int(args.get("offset") or 1), 1)
        chosen = lines[start - 1 : start - 1 + int(args.get("limit") or READ_LINES)]
        if not chosen:
            return "(empty)" if not lines else f"(the file has {len(lines)} lines)"
        return "\n".join(f"{number:>6}\t{line[:LINE_CHARS]}" for number, line in enumerate(chosen, start))

    def _write(self, args: dict[str, Any]) -> str:
        path = self._inside(str(args.get("file_path") or ""), write=True)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(args.get("content") or ""), encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"Cannot write {path}: {exc.strerror or exc}") from exc
        return f"Wrote {path}"

    def _edit(self, args: dict[str, Any]) -> str:
        path = self._inside(str(args.get("file_path") or ""), write=True)
        old, new = str(args.get("old_string") or ""), str(args.get("new_string") or "")
        if not old:
            raise ToolError("old_string is empty; use Write to create a file")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"Cannot read {path}: {exc.strerror or exc}") from exc
        found = text.count(old)
        if found == 0:
            raise ToolError(f"old_string was not found in {path}")
        if found > 1 and not args.get("replace_all"):
            raise ToolError(f"old_string appears {found} times in {path}; give more context or set replace_all")
        try:
            path.write_text(text.replace(old, new), encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"Cannot write {path}: {exc.strerror or exc}") from exc
        return f"Edited {path} ({found} replacement{'s' if found > 1 else ''})"

    def _glob(self, args: dict[str, Any]) -> str:
        root = self._inside(str(args.get("path") or "."), write=False)
        pattern = str(args.get("pattern") or "")
        if not pattern or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ToolError("pattern must be relative to path, without '..'")
        found = sorted(str(p) for p in root.glob(pattern) if p.is_file() and p.resolve().is_relative_to(root))
        more = f"\n(+{len(found) - GLOB_RESULTS} more)" if len(found) > GLOB_RESULTS else ""
        return "\n".join(found[:GLOB_RESULTS]) + more if found else "No files found"

    def _grep(self, args: dict[str, Any]) -> str:
        root = self._inside(str(args.get("path") or "."), write=False)
        try:
            regex = re.compile(str(args.get("pattern") or ""))
        except re.error as exc:
            raise ToolError(f"Invalid regular expression: {exc}") from exc
        only = str(args.get("glob") or "")
        matches: list[str] = []
        for file in _files(root):
            if only and not (fnmatch.fnmatch(file.name, only) or fnmatch.fnmatch(file.relative_to(root).as_posix(), only)):
                continue
            for number, line in _lines(file):
                if regex.search(line):
                    matches.append(f"{file}:{number}:{line[:500]}")
                if len(matches) > GREP_MATCHES:
                    return "\n".join(matches[:GREP_MATCHES]) + "\n(more matches cut)"
        return "\n".join(matches) or "No matches"

    # ---- shell ----------------------------------------------------------------------------------------------

    async def _bash(self, command: str, call_id: str) -> str:
        if not command.strip():
            raise ToolError("command is empty")
        try:
            proc = await asyncio.create_subprocess_shell(
                command, cwd=str(self.cwd), env=self.env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL
            )
        except OSError as exc:
            raise ToolError(f"Cannot start the command: {exc}") from exc
        notes: list[str] = []
        if self.guard is not None:
            self.guard.watch(f"{self.run_id}:{call_id}", command, proc.pid, on_stop=notes.append)  # the time limit of the run
        try:
            out, _ = await proc.communicate()
        except asyncio.CancelledError:
            kill_tree(proc.pid)  # the run was stopped: so is its command
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), KILL_WAIT_S)  # its pipes are closed, not left to the garbage collector
            raise
        text = out.decode("utf-8", "replace")[-BASH_OUTPUT_CHARS:].rstrip()
        return "\n".join([*([text] if text else []), *notes, f"(exit code {proc.returncode})"])


def _files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        paths = [Path(folder) / name for name in sorted(files)]
        found += [p for p in paths if p.resolve().is_relative_to(root)]  # a link out of the folder is not followed
    return found


def _lines(file: Path) -> list[tuple[int, str]]:
    try:
        if file.stat().st_size > GREP_FILE_BYTES:
            return []
        return list(enumerate(file.read_text(encoding="utf-8", errors="replace").splitlines(), 1))
    except OSError:
        return []
