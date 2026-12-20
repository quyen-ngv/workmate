"""AO-58: repo:test runs the branch's red pytest tests again on the tip of main; a test red there too does not fail it."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.services import test_scope
from mimions.services.checks import CheckResult

from .test_quality import build_ticket, git, repo_project
from .test_tests_catch_change import commit_all, office  # noqa: F401  (fixture)

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
RED = "def test_total():\n    assert 1 + 1 == 3\n"
GREEN = "def test_total():\n    assert 1 + 1 == 2\n"
TOTAL = "tests/test_shop.py::test_total"


def write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")


async def make_ticket(office: Office, tmp_path: Path, main: dict[str, str], branch: dict[str, str], profile: dict | None = None) -> tuple[int, Path]:  # noqa: F811
    """A ticket on branch t/x off main: main holds `main`, the branch's one commit writes `branch` and a code change."""
    project = await repo_project(office, tmp_path, profile={"test": PYTEST, "test_scope": "all", **(profile or {})})
    repo = Path(project.path)
    git(repo, "branch", "-M", "main")
    write(repo, {"pytest.ini": "[pytest]\n", ".gitignore": "__pycache__/\n", **main})
    commit_all(repo, "main")
    git(repo, "checkout", "-q", "-b", "t/x")
    write(repo, {"src/app.py": "def total(x):\n    return x + 0\n", **branch})
    commit_all(repo)
    return await build_ticket(office, project), repo


def commit_on_main(repo: Path, files: dict[str, str]) -> None:
    git(repo, "checkout", "-q", "main")
    write(repo, files)
    commit_all(repo, "fix on main")
    git(repo, "checkout", "-q", "t/x")


async def run_repo_test(office: Office, ticket_id: int, repo: Path) -> CheckResult:  # noqa: F811
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage("build")
    srun = await office.stages.ensure_run(ticket)
    [result] = await office.stages.checks.run(ticket, stage, srun, workspace=repo, run_id=None, only=["repo:test"])
    return result


def watch_folders(office: Office, monkeypatch: pytest.MonkeyPatch) -> list[Path]:  # noqa: F811
    """The folders test commands run in."""
    folders: list[Path] = []
    real = office.stages.checks.run_tests

    async def watched(argv, cwd, **kw):
        folders.append(Path(cwd))
        return await real(argv, cwd, **kw)

    monkeypatch.setattr(office.stages.checks, "run_tests", watched)
    return folders


def main_sha(repo: Path) -> str:
    return git(repo, "rev-parse", "main")


async def test_ac1_test_red_on_main_too_passes_with_a_warning(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "passed", result.summary
    assert result.summary.startswith("⚠️")
    assert TOTAL in result.summary
    assert main_sha(repo)[:7] in result.summary


async def test_ac1_two_tests_red_on_main_with_a_parametrized_one_both_count(office: Office, tmp_path: Path) -> None:  # noqa: F811
    tests = "import pytest\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_count(n):\n    assert n == 1\n\n" + RED
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": tests}, branch={})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "passed", result.summary
    assert result.data["preexisting"] == ["tests/test_shop.py::test_count[2]", TOTAL]


def test_ac1_failed_lines_of_pytest_give_the_node_ids() -> None:
    output = (
        "..F.F.E\n"
        "=========================== short test summary info ===========================\n"
        "FAILED tests/test_cart.py::test_price[a b] - AssertionError: assert 1 == 2\n"
        "FAILED tests/test_cart.py::TestCart::test_empty\n"
        "ERROR tests/test_tax.py - ModuleNotFoundError: No module named 'tax'\n"
        "  FAILED is not at the start of this line\n"
        "2 failed, 3 passed, 1 error in 0.52s\n"
    )

    nodeids = test_scope.failed_tests(output)

    assert nodeids == ["tests/test_cart.py::test_price[a b]", "tests/test_cart.py::TestCart::test_empty"]


async def test_ac1_command_after_a_test_red_on_main_still_fails_the_check(office: Office, tmp_path: Path) -> None:  # noqa: F811
    profile = {"test": [PYTEST, ["git", "rev-parse", "--verify", "no-such-ref"]]}
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={}, profile=profile)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert result.summary.startswith("`git rev-parse --verify no-such-ref` → exit 128")


async def test_ac2_test_green_on_main_fails_and_asks_to_merge_main_or_fix(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": GREEN}, branch={"tests/test_shop.py": RED})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert TOTAL in result.summary
    assert "gộp main hoặc sửa test" in result.summary


async def test_ac2_test_fixed_on_main_after_the_branch_left_fails(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})
    commit_on_main(repo, {"tests/test_shop.py": GREEN})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert result.data["branch"] == [TOTAL]


async def test_ac2_result_is_not_kept_when_main_is_fixed_and_the_branch_is_not(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})
    first = await run_repo_test(office, ticket, repo)
    commit_on_main(repo, {"tests/test_shop.py": GREEN})

    second = await run_repo_test(office, ticket, repo)

    assert (first.status, second.status) == ("passed", "failed")


async def test_ac3_red_on_main_and_red_on_the_branch_only_are_listed_apart(office: Office, tmp_path: Path) -> None:  # noqa: F811
    tax_green = "\n\ndef test_tax():\n    assert 10 * 2 == 20\n"
    tax_red = "\n\ndef test_tax():\n    assert 10 * 2 == 21\n"
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED + tax_green}, branch={"tests/test_shop.py": RED + tax_red})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert (result.data["preexisting"], result.data["branch"]) == ([TOTAL], ["tests/test_shop.py::test_tax"])
    assert "đỏ sẵn trên main" in result.summary


async def test_ac4_red_test_file_new_on_the_branch_is_the_branch_s(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": GREEN}, branch={"tests/test_new.py": RED})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert result.data["branch"] == ["tests/test_new.py::test_total"]


async def test_ac4_red_test_function_new_in_a_file_main_has_is_the_branch_s(office: Office, tmp_path: Path) -> None:  # noqa: F811
    tax_red = "\n\ndef test_tax():\n    assert 10 * 2 == 21\n"
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": GREEN}, branch={"tests/test_shop.py": GREEN + tax_red})

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert result.data["branch"] == ["tests/test_shop.py::test_tax"]


async def test_ac5_collection_error_fails_as_before_without_running_on_main(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": GREEN}, branch={"tests/test_shop.py": "import no_such_module\n"})
    folders = watch_folders(office, monkeypatch)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert result.summary.startswith(f"`{' '.join(PYTEST)[:80]}` → exit 2")
    assert folders == [repo]


async def test_ac5_command_that_is_not_pytest_fails_as_before_without_running_on_main(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    fake = [sys.executable, "-c", "print('FAILED tests/test_shop.py::test_total'); raise SystemExit(1)"]
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={}, profile={"test": fake})
    folders = watch_folders(office, monkeypatch)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert folders == [repo]


async def test_ac6_setup_that_fails_on_main_fails_the_check_with_the_reason(office: Office, tmp_path: Path) -> None:  # noqa: F811
    profile = {"setup": [sys.executable, "-c", "raise SystemExit(1)"]}
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={}, profile=profile)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert "không so được với main" in result.summary
    assert "lệnh setup" in result.summary


async def test_ac6_main_branch_missing_fails_the_check_with_the_reason(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})
    await office.projects.configure((await office.tickets.get(ticket)).project_id, main_branch="trunk")

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert "không so được với main: không đọc được commit đỉnh của nhánh trunk" in result.summary


async def test_ac6_run_on_main_that_times_out_fails_the_check(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})
    real = office.stages.checks.run_tests

    async def slow_on_main(argv, cwd, **kw):
        return (124, "timeout after 5s", 5.0) if Path(cwd) != repo else await real(argv, cwd, **kw)

    monkeypatch.setattr(office.stages.checks, "run_tests", slow_on_main)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "failed"
    assert "không so được với main: lệnh test hết giờ trên main" in result.summary


@pytest.mark.parametrize(
    ("main", "branch", "status"),
    [({"tests/test_shop.py": RED}, {}, "passed"), ({"tests/test_shop.py": GREEN}, {"tests/test_shop.py": RED}, "failed")],
    ids=["red-on-main", "green-on-main"],
)
async def test_ac7_scratch_worktree_is_gone_after_the_run_on_main(
    office: Office, tmp_path: Path, main: dict, branch: dict, status: str  # noqa: F811
) -> None:
    ticket, repo = await make_ticket(office, tmp_path, main=main, branch=branch)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == status, result.summary
    assert ".mainred-" not in git(repo, "worktree", "list", "--porcelain")


async def test_ac7_leftover_scratch_worktree_of_a_run_on_main_is_removed_at_start(office: Office, tmp_path: Path) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={})
    leftover = office.settings.workspaces_dir / ".mainred-AO-1"
    git(repo, "worktree", "add", "--detach", str(leftover), "HEAD")

    dropped = await office.workspace_care.drop_leftovers()

    assert dropped == [str(leftover)]
    assert ".mainred-AO-1" not in git(repo, "worktree", "list", "--porcelain")


async def test_ac8_green_branch_runs_nothing_on_main(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await make_ticket(office, tmp_path, main={"tests/test_shop.py": RED}, branch={"tests/test_shop.py": GREEN})
    folders = watch_folders(office, monkeypatch)

    result = await run_repo_test(office, ticket, repo)

    assert result.status == "passed"
    assert result.summary.startswith("1 lệnh chạy thành công")
    assert folders == [repo]
