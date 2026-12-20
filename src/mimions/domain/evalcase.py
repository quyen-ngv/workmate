"""An eval case (AO-32): a closed ticket replayed from the commit before its fix, graded by deterministic criteria.

A case is one YAML file in `evals/cases/`; its name is the case id. The AI never sees the fix: it works on a clone
that stops at `base_commit`; after the build stage the files under `hidden_paths` that the fix commit changed are put
in the worktree, then every entry of `tests` must pass and every file of `must_change` must differ from the base.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, ValidationError

DEFAULT_TEST_COMMAND = ["uv", "run", "pytest", "-q", "-n0", "-p", "no:cacheprovider"]
TABLE_HEAD = "| Ca | Kết quả | USD | Giây | Vòng check | Lý do |\n|---|---|---|---|---|---|"


class EvalCaseError(ValueError):
    """A case file that cannot be run: it names the file and what is wrong."""


class EvalCase(BaseModel):
    id: str
    title: str
    description: str = Field(min_length=1)
    base_commit: str = Field(min_length=1)  # the parent of the fix: what the AI starts from
    fix_commit: str = Field(min_length=1)  # the real fix: its test files are the hidden tests
    tests: list[str] = Field(min_length=1)  # each one is appended to test_command and must pass (a pytest node id)
    must_change: list[str] = Field(min_length=1)  # paths that must differ from base_commit after the build
    repo: str | None = None  # path or URL; None = the git repo that holds the case file
    hidden_paths: list[str] = Field(default_factory=lambda: ["tests/"])  # what the fix changed here is hidden from the AI
    test_command: list[str] = Field(default_factory=lambda: list(DEFAULT_TEST_COMMAND))
    test_timeout_s: float = 900
    profile: dict = Field(default_factory=dict)  # the project profile of the temporary office (build/test/lint commands)
    source_file: Path | None = None


class EvalResult(BaseModel):
    case: str
    passed: bool
    cost_usd: float
    seconds: float
    check_rounds: int  # stage_complete calls that some check failed, plus one (every stage together)
    reason: str = ""
    stage: str | None = None  # the ticket's stage when the case ended
    gate: str | None = None  # the gate whose card was open when the case ended


class VerifyReport(BaseModel):
    """Whether a case is fit to grade: its hidden tests fail at the base commit and pass at the fix."""

    case: str
    ok: bool
    reason: str = ""


def load_case(path: Path) -> EvalCase:
    """Read one case file.

    Raises:
        EvalCaseError: the file is not YAML or a field is missing or empty; the message names the file and the fields.
    """
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise EvalCaseError(f"{path}: không đọc được YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise EvalCaseError(f"{path}: file ca phải là một mapping YAML")
    try:
        return EvalCase.model_validate({"title": path.stem, **data, "id": path.stem, "source_file": path})
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
        raise EvalCaseError(f"{path}: thiếu hoặc rỗng trường {', '.join(fields)}") from exc


def load_cases(paths: list[Path]) -> list[EvalCase]:
    """Every case, or EvalCaseError for the first file that cannot run: nothing runs before all of them are read."""
    return [load_case(path) for path in paths]


def case_files(paths: list[Path]) -> list[Path]:
    """The case files named on the command line: a folder stands for its *.yaml files, in name order."""
    files = []
    for path in paths:
        files.extend(sorted(path.glob("*.yaml")) if path.is_dir() else [path])
    return files


def format_table(results: list[EvalResult]) -> str:
    """The results as a Markdown table, one row per case."""
    rows = [
        f"| {r.case} | {'qua' if r.passed else 'không'} | {r.cost_usd:.2f} | {r.seconds:.0f} | {r.check_rounds} | {r.reason} |"
        for r in results
    ]
    return "\n".join([TABLE_HEAD, *rows])
