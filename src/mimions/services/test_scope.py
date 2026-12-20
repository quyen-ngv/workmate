"""Which tests a change needs (`test_scope: changed`, the default): the test files the branch touched and the test
files that mention a file it touched. The whole suite still runs when the change is one every test depends on, when
no test names the change, or when the project's runner cannot take a list of files (declare `test_changed` then).

Other tools (Jenkins, SonarQube …) run the whole suite for a client; this keeps the office's own loop short."""

from __future__ import annotations

import ast
import asyncio
import fnmatch
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# changed: the test files that name a changed file; touched: only the test files the branch added or changed
SCOPES = ("changed", "touched", "all")
# a file of these names changes what every test sees
WHOLE_SUITE = (
    "conftest.py", "pyproject.toml", "uv.lock", "poetry.lock", "requirements*.txt", "setup.cfg", "setup.py", "pytest.ini", "tox.ini",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "jest.config.*", "vitest.config.*", "tsconfig*.json",
    "pom.xml", "build.gradle*", "settings.gradle*", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
)  # fmt: skip
RUNNABLE = ("test_*", "*_test.*", "*.test.*", "*.spec.*", "*Test.*", "*Tests.*")  # a file the runner collects tests from
TAKES_FILES = ("pytest", "py.test", "jest", "vitest")  # runners that take test files as trailing arguments
JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")
RUNNER_FILES = {"pytest": (".py",), "py.test": (".py",), "jest": JS, "vitest": JS}  # the files each runner collects
PLACEHOLDER = "{tests}"
GENERIC = {"index", "main", "mod", "utils", "util", "types", "base", "common", "core", "app"}  # too common to search by
MAX_TESTS = 120
MOST, MIN_TESTS_FOR_MOST = 0.5, 8  # a changed file named by more than half of the tests (of 8 or more) is central
MAX_ARG_CHARS = 16000  # a Windows command line holds about 32k
MAX_FILE_BYTES = 1_000_000
TEST_DIRS = {"test", "tests", "testing", "__tests__", "spec"}
# test_related (AO-62): files at most, files per runner call, seconds for all its calls
RELATED_LIMIT, RELATED_BATCH, RELATED_BUDGET_S = 15, 5, 300.0
# pytest's summary line of a red test: "FAILED tests/a.py::test_x[a b] - AssertionError: …" (the id stops at " - ")
FAILED_LINE = re.compile(r"^FAILED ([^\s\[]+(?:\[[^\]]*\])?)", re.MULTILINE)


@dataclass
class Plan:
    """The commands to run and, in words, what they cover."""

    commands: list[list[str]]
    scope: str  # "changed" | "all"
    note: str
    tests: list[str] = field(default_factory=list)
    central: list[str] = field(default_factory=list)  # changed files most tests name, left out of `tests`

    @property
    def data(self) -> dict[str, Any]:
        return {"scope": self.scope, "scope_note": self.note, "tests": len(self.tests)}


# test checks the office settings or one ticket can turn off. repo:test off = the owner takes the merge's test run
# (the whole suite on the merge result) as the only one for that ticket
# merge_test is not a stage check: the test run on the merge result, before main moves (services/merges.py);
# merge_gate neither: the short run on the merge result when merge_test is off (AO-50)
OPTIONAL = ("repo:test", "tests_catch_change", "flaky_rerun", "merge_test", "merge_gate")
DEFAULT_ROUND_LIMIT = 3


def ticket_options(ticket: Any) -> dict[str, Any]:
    """The choices a ticket made for itself: {"test_scope": "changed"|"all", "<optional check>": bool, "round_limit": int};
    {} = none."""
    raw = getattr(ticket, "checks_json", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return clean_options(data) if isinstance(data, dict) else {}


def clean_options(data: dict[str, Any]) -> dict[str, Any]:
    """Only what a ticket may choose, in the right types; anything else (and None: "follow the settings") is dropped."""
    out: dict[str, Any] = {}
    if data.get("test_scope") in SCOPES:
        out["test_scope"] = data["test_scope"]
    for check in OPTIONAL:
        if isinstance(data.get(check), bool):
            out[check] = data[check]
    limit = data.get("round_limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
        out["round_limit"] = limit
    cap = data.get("cost_cap_usd")  # this ticket's own cost cap in USD (services/budget.py); 0 = no cap for it
    if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap >= 0:
        out["cost_cap_usd"] = float(cap)
    return out


def round_limit(settings: Any, ticket: Any) -> int:
    """Failed stage_complete rounds allowed before a person is called (AO-23): the ticket's own, then the office's; 0 = none."""
    own = ticket_options(ticket).get("round_limit")
    if own is not None:
        return int(own)
    return max(int(getattr(settings, "check_round_limit", DEFAULT_ROUND_LIMIT)), 0)


def scope_of(settings: Any, profile: dict[str, Any], ticket: Any = None) -> str:
    """The ticket's own choice wins, then the project's `test_scope`, then the office setting."""
    value = str(ticket_options(ticket).get("test_scope") or profile.get("test_scope") or getattr(settings, "test_scope", "changed") or "changed").lower()
    return value if value in SCOPES else "changed"


def check_off(settings: Any, ticket: Any, check_id: str) -> str | None:
    """Why an optional check does not run for this ticket (words for its result), None when it runs."""
    if check_id not in OPTIONAL:
        return None
    own = ticket_options(ticket).get(check_id)
    if own is not None:
        return None if own else "tắt cho riêng ticket này"
    return "tắt trong Cài đặt (bật riêng cho ticket được)" if check_id in (getattr(settings, "checks_off", None) or []) else None


def runnable(path: str) -> bool:
    *folders, name = path.replace("\\", "/").split("/")
    if not any(fnmatch.fnmatchcase(name, pat) for pat in RUNNABLE):
        return False
    # under src/ a test_* module is code (services/test_scope.py), unless it sits in a test folder (AO-62); the
    # runners' own suffixes (page.test.ts, FooTest.java) still mark a test next to the code
    return not ("src" in folders and fnmatch.fnmatchcase(name, "test_*") and not TEST_DIRS & set(folders))


def needs_whole_suite(changed: list[str]) -> str | None:
    for path in changed:
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        if any(fnmatch.fnmatchcase(name, pat) for pat in WHOLE_SUITE):
            return name
    return None


def names_of(path: str) -> list[str]:
    """What a test would write to mean this file: its file name (team.js) and its module name (overlap)."""
    parts = path.replace("\\", "/").split("/")
    base = parts[-1]
    stem = base.split(".", 1)[0]
    if stem in ("__init__", "index", "mod") and len(parts) > 1:
        stem = parts[-2]  # the package is what a test names
    out = [base]
    if len(stem) >= 4 and stem.lower() not in GENERIC:
        out.append(stem)
    return out


def select(ws: Path, changed: list[str], tracked: list[str], skip_central: bool = False) -> tuple[list[str], str | None]:
    """(test files the change needs, as paths from the repo root; the changed files most tests name, if any).
    A central file makes the list empty (the whole suite), unless `skip_central`: then the tests of the other
    changed files are kept (test_related, AO-60: one comment line in config.py made the AI run the whole suite)."""
    tests = sorted({p for p in [*tracked, *changed] if runnable(p) and (ws / p).is_file()})
    chosen = {p for p in changed if p in tests}
    words = {w: p for p in changed if p not in tests for w in names_of(p)}  # word → the changed file it stands for
    if not words:
        return sorted(chosen), None
    pattern = _name_pattern(words)
    named: dict[str, set[str]] = {w: set() for w in words}  # word → the tests that write it
    for test in tests:
        text = _read(ws / test)
        if text is None:
            continue
        for word in set(pattern.findall(text)):
            named[word].add(test)
    # most tests name it: the change reaches the whole suite
    central = sorted({words[w] for w, hits in named.items() if len(tests) >= MIN_TESTS_FOR_MOST and len(hits) > len(tests) * MOST})
    if central and not skip_central:
        return [], ", ".join(central)
    for word, hits in named.items():
        if words[word] not in central:
            chosen |= hits
    return sorted(chosen), ", ".join(central) or None


def related(ws: Path, main: str, plan: Plan) -> tuple[list[str], list[str]]:
    """(the test files test_related runs, most related first, at most RELATED_LIMIT; the related ones left out).
    Order: test files the branch changed, tests that import a changed module, tests that import a module of the repo
    importing one (1 step), then tests that only name a changed file; more mentions first within each (AO-62)."""
    changed = [p for p in _changed(ws, main) or [] if p not in plan.central]
    python = [p for p in _git_lines(ws, "ls-files") or [] if p.endswith(".py") and (ws / p).is_file()]
    imports = {p: _imports(ws, p) for p in python}
    targets = {_module(p) for p in changed if p.endswith(".py") and not runnable(p)}
    near = {_module(p) for p in python if not runnable(p) and imports[p] & targets} - targets
    rank = dict.fromkeys(plan.tests, 3)
    for test in python:
        if runnable(test) and imports[test] & targets:
            rank[test] = 1
        elif runnable(test) and imports[test] & near:
            rank[test] = 2
    for path in changed:
        if path in rank or (runnable(path) and (ws / path).is_file()):
            rank[path] = 0
    words = [w for p in changed if not runnable(p) for w in names_of(p)]
    pattern = _name_pattern(words) if words else None

    def mentions(test: str) -> int:
        text = _read(ws / test) if pattern else None
        return len(pattern.findall(text)) if pattern and text else 0

    ordered = sorted(rank, key=lambda test: (rank[test], -mentions(test), test))
    return ordered[:RELATED_LIMIT], ordered[RELATED_LIMIT:]


def _name_pattern(words: Any) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(" + "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True)) + r")(?!\w)")


def _read(file: Path) -> str | None:
    try:
        if file.stat().st_size > MAX_FILE_BYTES:
            return None
        return file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _module(path: str) -> str:
    """The dotted name Python imports a file by: src/mimions/services/checks.py → mimions.services.checks."""
    parts = path.replace("\\", "/").removesuffix(".py").split("/")
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(ws: Path, path: str) -> set[str]:
    """Every module a Python file imports, imports inside functions included; `from a import b` gives a and a.b."""
    text = _read(ws / path)
    try:
        tree = ast.parse(text or "")
    except (SyntaxError, ValueError):
        return set()
    package = _module(path).split(".")
    if not path.endswith("__init__.py"):
        package = package[:-1]
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ".".join([*package[: len(package) - node.level + 1], *(node.module or "").split(".")]) if node.level else node.module or ""
            base = base.strip(".")
            out.add(base)
            out.update(f"{base}.{alias.name}" for alias in node.names)
    return out


def commands_for(profile: dict[str, Any], full: list[list[str]], tests: list[str], command_list: Any) -> list[list[str]] | None:
    """The project's commands narrowed to `tests`, None when they cannot be narrowed."""
    declared = command_list(profile, "test_changed")
    if declared:
        out = []
        for argv in declared:
            row: list[str] = []
            for arg in argv:
                row.extend(tests) if arg == PLACEHOLDER else row.append(arg)
            out.append(row)
        return out
    # the command that is a known runner takes the files; the others (a linter before it …) run as they are
    takes = [any(tool in arg for arg in argv for tool in TAKES_FILES) for argv in full]
    if not any(takes):
        return None
    out = []
    for argv, t in zip(full, takes, strict=True):
        if not t:
            out.append(list(argv))
            continue
        # a runner gets only the files of its language: pytest exits 5 on a .mjs file before running any test (AO-16)
        tool = next(tool for arg in argv for tool in TAKES_FILES if tool in arg)
        own = [f for f in tests if f.split("::")[0].lower().endswith(RUNNER_FILES[tool])]  # a file or a pytest node id
        if own:
            out.append([*argv, *own])
    return out or None


def takes_files(argv: list[str]) -> bool:
    """A known runner, that takes test files as trailing arguments."""
    return any(tool in arg for arg in argv for tool in TAKES_FILES)


def runs_pytest(argv: list[str]) -> bool:
    return any("pytest" in arg or "py.test" in arg for arg in argv)


def failed_tests(output: str) -> list[str]:
    """The node ids of pytest's `FAILED <nodeid>` lines, in order, each once; ERROR lines (collection, fixtures) are not
    tests that ran red."""
    return list(dict.fromkeys(FAILED_LINE.findall(output)))


def gate_tests(ws: Path, main: str, listed: list[str]) -> list[str] | None:
    """The files of the merge gate: the listed ones the repo has, then the test files the branch added or changed;
    None when git cannot tell what the branch changed."""
    changed = _changed(ws, main)
    if changed is None:
        return None
    own = [p for p in listed if (ws / p).is_file()]
    return own + [p for p in changed if p not in own and runnable(p) and (ws / p).is_file()]


def gate_commands(profile: dict[str, Any], full: list[list[str]], tests: list[str], command_list: Any) -> list[list[str]] | None:
    """The project's test commands narrowed to the merge gate's files, without the commands that take no files (a
    linter before the runner); None when no command takes a list of files."""
    if command_list(profile, "test_changed"):
        return commands_for(profile, full, tests, command_list)
    if not any(takes_files(argv) for argv in full):
        return None
    return [argv for argv in commands_for(profile, full, tests, command_list) or [] if takes_files(argv)]


def _git_lines(ws: Path, *args: str) -> list[str] | None:
    try:
        res = subprocess.run(["git", "-C", str(ws), "-c", "core.quotepath=off", *args], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line for line in res.stdout.splitlines() if line.strip()] if res.returncode == 0 else None


def _changed(ws: Path, main: str) -> list[str] | None:
    """Files the branch changed since it left `main`, plus what is not committed yet."""
    committed = _git_lines(ws, "diff", "--name-only", "--no-renames", f"{main}...HEAD")
    status = _git_lines(ws, "status", "--porcelain", "--untracked-files=all")
    if committed is None or status is None:
        return None
    loose = [line[3:].split(" -> ")[-1].strip().strip('"') for line in status]
    return sorted({*committed, *loose})


def _plan(
    ws: Path, main: str, profile: dict[str, Any], full: list[list[str]], command_list: Any, scope: str = "changed", skip_central: bool = False
) -> Plan:
    def whole(why: str) -> Plan:
        return Plan(full, "all", f"toàn bộ test ({why})")

    changed = _changed(ws, main)
    if changed is None:
        return whole(f"không đọc được thay đổi so với nhánh {main}")
    if not changed:
        return whole("nhánh chưa có thay đổi nào")
    if scope == "touched":
        own = sorted(p for p in changed if runnable(p) and (ws / p).is_file())
        if not own:  # nothing to give the runner: the other commands (lint...) still run
            rest = [list(argv) for argv in full if not any(tool in arg for arg in argv for tool in TAKES_FILES)]
            return Plan(rest, "touched", "nhánh không thêm hay sửa file test nào, không chạy test")
        commands = commands_for(profile, full, own, command_list)
        if commands is None:
            return whole("lệnh test của project không nhận danh sách file; khai `test_changed` có {tests} trong profile")
        return Plan(commands, "touched", f"chỉ {len(own)} file test mới hoặc đã sửa của nhánh", own)
    if name := needs_whole_suite(changed):
        return whole(f"thay đổi có {name}, file mà mọi test phụ thuộc")
    tests, central = select(ws, changed, _git_lines(ws, "ls-files") or [], skip_central)
    if central and not tests:
        return whole(f"hơn nửa số file test nhắc tới {central}")
    if not tests:
        return whole("không tìm thấy file test nào nhắc tới các file đã đổi")
    if len(tests) > MAX_TESTS or sum(len(t) + 1 for t in tests) > MAX_ARG_CHARS:
        return whole(f"thay đổi liên quan tới {len(tests)} file test")
    commands = commands_for(profile, full, tests, command_list)
    if commands is None:
        return whole("lệnh test của project không nhận danh sách file; khai `test_changed` có {tests} trong profile để chạy theo thay đổi")
    note = f"{len(tests)} file test liên quan tới {len(changed)} file đã đổi"
    if central:
        note += f"; bỏ qua {central} (hơn nửa số file test nhắc tới), toàn bộ test chạy ở check repo:test khi stage_complete"
    return Plan(commands, "changed", note, tests, central.split(", ") if central else [])


async def plan(settings: Any, ws: Path, main: str, profile: dict[str, Any], full: list[list[str]], command_list: Any, ticket: Any = None) -> Plan:
    """The test commands of this round. `full` is the project's whole test command."""
    scope = scope_of(settings, profile, ticket)
    if scope == "all":
        return Plan(full, "all", "toàn bộ test (cài đặt)")
    if not (ws / ".git").exists():
        return Plan(full, "all", "toàn bộ test (không phải git worktree)")
    return await asyncio.to_thread(_plan, ws, main, profile, full, command_list, scope)
