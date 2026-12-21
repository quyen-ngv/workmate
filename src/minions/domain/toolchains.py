"""Toolchain packs: what the office knows about a language's tools, kept as data instead of code.

A pack is a YAML file (templates/toolchains/*.yaml ship with the office; <data>/toolchains/*.yaml adds a language or
replaces a shipped pack of the same id). It says which files mark a repo of the language, the commands to propose
for a new project, the files every test depends on, and for each test runner: whether it takes test files, which
files it collects, how its log names a red test and which exit codes mean "some tests red".

The office keeps the decisions (narrow the run, compare with main); the packs say how one
language's tools look. Like the harnesses of other coding agents (Stripe's blueprints run each repo's own linters and
tests, Codex runs the repo's setup script), the project's profile commands stay the source of truth: a pack only
proposes them and reads their output.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import yaml

BUILTIN_DIR = Path(__file__).resolve().parent.parent / "templates" / "toolchains"
_extra_dirs: list[Path] = []


@dataclass(frozen=True)
class Runner:
    match: tuple[str, ...]
    takes_files: bool = False
    files: tuple[str, ...] = ()
    failed: re.Pattern[str] | None = None
    red_exit: tuple[int, ...] = (1,)

    def runs(self, argv: list[str]) -> bool:
        """A word of the command names this runner (`uv run pytest`, `npx vitest`); several words must follow each
        other (`go test`)."""
        line = " ".join(argv)
        # several words match whole words only: "cargo test" must not read as "go test"
        return any(re.search(rf"(?<![\w.-]){re.escape(word)}(?![\w-])", line) if " " in word else any(word in arg for arg in argv) for word in self.match)


@dataclass(frozen=True)
class Pack:
    id: str
    name: str
    detect: tuple[str, ...] = ()
    suggest: dict[str, list[list[str]]] = field(default_factory=dict)
    whole_suite_files: tuple[str, ...] = ()
    test_files: tuple[str, ...] = ()
    runners: tuple[Runner, ...] = ()


def configure(data_dir: Path | None) -> None:
    """Also read <data_dir>/toolchains/*.yaml (the office calls it once at start)."""
    _extra_dirs.clear()
    if data_dir is not None:
        _extra_dirs.append(Path(data_dir) / "toolchains")
    packs.cache_clear()


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(str(v) for v in value) if isinstance(value, list) else ()


def _regex(value: Any) -> re.Pattern[str] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return re.compile(value, re.MULTILINE)
    except re.error:
        return None


def parse(data: dict[str, Any]) -> Pack | None:
    """A pack from the YAML of one file; None when it has no id."""
    if not isinstance(data, dict) or not data.get("id"):
        return None
    runners = []
    for raw in data.get("runners") or []:
        if not isinstance(raw, dict) or not _strings(raw.get("match")):
            continue
        exits = tuple(int(c) for c in raw.get("red_exit") or [1] if isinstance(c, int))
        runners.append(Runner(
            match=_strings(raw["match"]), takes_files=bool(raw.get("takes_files")), files=tuple(f.lower() for f in _strings(raw.get("files"))),
            failed=_regex(raw.get("failed")), red_exit=exits or (1,),
        ))  # fmt: skip
    suggest = {
        str(k): [[str(a) for a in argv] for argv in v if isinstance(argv, list)]
        for k, v in (data.get("suggest") or {}).items()
        if isinstance(v, list)
    }
    return Pack(
        id=str(data["id"]), name=str(data.get("name") or data["id"]), detect=_strings(data.get("detect")), suggest=suggest,
        whole_suite_files=_strings(data.get("whole_suite_files")), test_files=_strings(data.get("test_files")), runners=tuple(runners),
    )  # fmt: skip


@cache
def packs() -> tuple[Pack, ...]:
    """Every pack: the shipped ones, then the office's own (same id replaces). A file that is not valid YAML is skipped."""
    found: dict[str, Pack] = {}
    for folder in (BUILTIN_DIR, *_extra_dirs):
        if not folder.is_dir():
            continue
        for file in sorted(folder.glob("*.y*ml")):
            try:
                pack = parse(yaml.safe_load(file.read_text(encoding="utf-8")) or {})
            except (OSError, yaml.YAMLError):
                continue
            if pack:
                found[pack.id] = pack
    return tuple(found.values())


def runner_for(argv: list[str]) -> Runner | None:
    return next((r for p in packs() for r in p.runners if r.runs(argv)), None)


def takes_files(argv: list[str]) -> bool:
    """A known runner that takes test files as trailing arguments."""
    runner = runner_for(argv)
    return bool(runner and runner.takes_files)


def own_files(argv: list[str], tests: list[str]) -> list[str]:
    """The tests a runner collects: pytest exits 5 on a .mjs file before running any test (AO-16)."""
    runner = runner_for(argv)
    if runner is None or not runner.files:
        return list(tests)
    return [t for t in tests if t.split("::")[0].lower().endswith(runner.files)]  # a file or a test id like a.py::t


def failed_tests(output: str, argv: list[str] | None = None) -> list[str]:
    """The ids of the red tests the runner's log names, in order, each once, when the runner can be given them back
    (it takes test files); [] otherwise. Without `argv`: pytest's lines (the office's oldest caller)."""
    runner = runner_for(argv) if argv is not None else runner_for(["pytest"])
    if runner is None or runner.failed is None or not runner.takes_files:
        return []
    return list(dict.fromkeys(runner.failed.findall(output)))


def ran_tests(argv: list[str], code: int) -> bool:
    """Whether an exit code means the tests ran (all green, or some red), not "ran nothing to compare"."""
    runner = runner_for(argv)
    return code == 0 or code in (runner.red_exit if runner else (1,))


def whole_suite_files() -> tuple[str, ...]:
    return tuple(dict.fromkeys(name for p in packs() for name in p.whole_suite_files))


def test_file_globs() -> tuple[str, ...]:
    return tuple(dict.fromkeys(g for p in packs() for g in p.test_files))


def detect(repo: Path) -> list[Pack]:
    """The packs whose marker files sit at the root of `repo`, in pack order."""
    try:
        names = [p.name for p in repo.iterdir() if p.is_file()]
    except OSError:
        return []
    return [p for p in packs() if any(fnmatch.fnmatchcase(n, pat) for n in names for pat in p.detect)]


def suggest(repo: Path) -> dict[str, Any]:
    """The project commands to propose for `repo`: the first detected pack's, with the languages found."""
    found = detect(repo)
    if not found:
        return {"toolchains": [], "commands": {}}
    return {"toolchains": [{"id": p.id, "name": p.name} for p in found], "commands": found[0].suggest}
