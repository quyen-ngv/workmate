"""test_related picks tests by import, at most RELATED_LIMIT files, and runs them in batches under one time cap (AO-62)."""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from minions.services import test_scope
from minions.services.checks import command_list
from minions.tools.registry import ToolCtx

REPO = Path(__file__).resolve().parents[1]
FAKE_RUNNER = 'import sys, time\nfor name in sys.argv[1:]:\n    if "slow" in name:\n        time.sleep(30)\n    print("ran", name)\n'


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


def make_repo(root: Path, files: dict[str, str]) -> Path:
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    git(root, "checkout", "-q", "-b", "t/work")
    return root


def change(repo: Path, name: str) -> None:
    with (repo / name).open("a", encoding="utf-8") as f:
        f.write("# changed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"change {name}")


def plan_of(repo: Path) -> test_scope.Plan:
    return test_scope._plan(repo, "main", {}, [["pytest"]], command_list, "changed", True)


@pytest.fixture
def billing_repo(tmp_path) -> Path:
    return make_repo(tmp_path, {
        "src/app/billing.py": "def total(): return 1\n",
        "src/app/invoice.py": "from app.billing import total\n",
        "tests/test_billing.py": "from app import billing\n",
        "tests/test_invoice.py": "from app.invoice import total\n\n# billing\n",
        "tests/test_report.py": "SOURCE = 'billing'\n",
        "tests/test_report_totals.py": "SOURCE = 'billing'\nOTHER = 'billing'\n",
    })  # fmt: skip


def test_ac1_related_puts_importers_first_then_one_step_importers_then_tests_that_only_name_it(billing_repo) -> None:
    change(billing_repo, "src/app/billing.py")

    chosen, dropped = test_scope.related(billing_repo, "main", plan_of(billing_repo))

    assert chosen == ["tests/test_billing.py", "tests/test_invoice.py", "tests/test_report_totals.py", "tests/test_report.py"]
    assert dropped == []


def test_ac1_related_over_the_limit_lists_the_files_it_left_out(billing_repo, monkeypatch) -> None:
    monkeypatch.setattr(test_scope, "RELATED_LIMIT", 2)
    change(billing_repo, "src/app/billing.py")

    chosen, dropped = test_scope.related(billing_repo, "main", plan_of(billing_repo))

    assert chosen == ["tests/test_billing.py", "tests/test_invoice.py"]
    assert dropped == ["tests/test_report_totals.py", "tests/test_report.py"]


def test_ac1_related_puts_a_test_file_the_branch_changed_before_the_importers(billing_repo) -> None:
    change(billing_repo, "src/app/billing.py")
    change(billing_repo, "tests/test_report.py")

    chosen, _dropped = test_scope.related(billing_repo, "main", plan_of(billing_repo))

    assert chosen[0] == "tests/test_report.py"


def test_ac1_related_for_the_real_checks_py_runs_at_most_15_files_and_lists_the_rest(monkeypatch) -> None:
    # the AO-58 case: 44 test files name "checks", 17 import services/checks.py
    monkeypatch.setattr(test_scope, "_changed", lambda _ws, _main: ["src/minions/services/checks.py"])
    named, _central = test_scope.select(REPO, ["src/minions/services/checks.py"], test_scope._git_lines(REPO, "ls-files") or [], True)

    chosen, dropped = test_scope.related(REPO, "main", test_scope.Plan([], "changed", "", named))

    assert (len(chosen), len(dropped) > 0) == (15, True)


def test_ac1_related_for_the_real_checks_py_chooses_no_file_that_only_names_checks(monkeypatch) -> None:
    monkeypatch.setattr(test_scope, "_changed", lambda _ws, _main: ["src/minions/services/checks.py"])
    named, _central = test_scope.select(REPO, ["src/minions/services/checks.py"], test_scope._git_lines(REPO, "ls-files") or [], True)

    chosen, _dropped = test_scope.related(REPO, "main", test_scope.Plan([], "changed", "", named))

    imports_checks = re.compile(r"minions\.services\.checks\b|from minions\.services import \(?[\w\s,]*\bchecks\b")
    assert [test for test in chosen if not imports_checks.search((REPO / test).read_text(encoding="utf-8"))] == []


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/minions/services/test_scope.py", False),
        ("src/pkg/tests/test_pkg.py", True),
        ("src/web/page.test.ts", True),
        ("tests/test_billing.py", True),
    ],
)
def test_ac2_runnable_takes_a_test_named_module_under_src_as_code(path: str, expected: bool) -> None:
    assert test_scope.runnable(path) is expected


def test_ac2_the_merge_gate_leaves_out_a_changed_test_named_module_under_src(billing_repo) -> None:
    (billing_repo / "src/app/test_scope.py").write_text("def pick(): return 1\n", encoding="utf-8")
    change(billing_repo, "tests/test_report.py")

    files = test_scope.gate_tests(billing_repo, "main", [])

    assert files == ["tests/test_report.py"]


def tool_ctx(repo: Path, full: list[str]) -> ToolCtx:
    ticket = SimpleNamespace(id=1, key="AO-1", project_id=7)
    project = SimpleNamespace(profile={"test": full}, main_branch="main")

    async def get_ticket(_ticket_id: int) -> SimpleNamespace:
        return ticket

    async def get_project(_project_id: int) -> SimpleNamespace:
        return project

    office = SimpleNamespace(tickets=SimpleNamespace(get=get_ticket), projects=SimpleNamespace(get=get_project))
    return ToolCtx(office, None, None, "run_1", ticket_id=1, workspace=repo)  # type: ignore[arg-type]


async def test_ac3_test_related_over_its_time_cap_returns_the_finished_batch_and_the_files_not_run(tmp_path, monkeypatch) -> None:
    from minions.tools.stage_tools import test_related  # imported here: pytest would collect a test_* name at module level

    monkeypatch.setattr(test_scope, "RELATED_BUDGET_S", 1.0)
    monkeypatch.setattr(test_scope, "RELATED_BATCH", 1)
    repo = make_repo(tmp_path, {
        "fake_pytest.py": FAKE_RUNNER,
        "src/app/clock.py": "def now(): return 1\n",
        "tests/test_clock_a.py": "from app import clock\n",
        "tests/test_clock_b_slow.py": "from app import clock\n",
        "tests/test_clock_c.py": "from app import clock\n",
    })  # fmt: skip
    change(repo, "src/app/clock.py")
    started = time.monotonic()

    out = await test_related({}, tool_ctx(repo, [sys.executable, "fake_pytest.py"]))

    assert time.monotonic() - started < 10
    assert "fake_pytest.py tests/test_clock_a.py → exit 0" in out
    assert "fake_pytest.py tests/test_clock_b_slow.py → exit 124" in out
    assert out.endswith("Time cap of 1s reached; not run: tests/test_clock_c.py")
