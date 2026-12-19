"""AO-19: tests_catch_change makes its mutant in a scratch git worktree; the ticket's worktree is never touched."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings

from .seed import seed_db
from .test_quality import build_ticket, git, repo_project
from .test_tests_catch_change import DOUBLE, GOOD, commit_all, make_cmd, run_check, setup, snapshot


@pytest.fixture
async def office(tmp_path):
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


def tree_state(repo: Path) -> tuple[str, ...]:
    """HEAD, status, file contents and the index of a worktree."""
    return (*snapshot(repo), git(repo, "ls-files", "-s"))


async def scratch_of(office: Office, ticket_id: int) -> Path:
    return office.settings.workspaces_dir / f".mutant-{(await office.tickets.get(ticket_id)).key}"


def watch_tests(office: Office, monkeypatch: pytest.MonkeyPatch, repo: Path) -> dict:
    """Record the ticket's worktree and the folder of the test command at the moment the mutant's tests run."""
    seen: dict = {}
    real = office.stages.checks.run_tests

    async def watched(argv, cwd, **kw):
        seen["tree"], seen["cwd"] = tree_state(repo), Path(cwd)
        return await real(argv, cwd, **kw)

    monkeypatch.setattr(office.stages.checks, "run_tests", watched)
    return seen


async def test_ac1_ticket_worktree_is_unchanged_while_the_mutant_tests_run(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    before = tree_state(repo)
    seen = watch_tests(office, monkeypatch, repo)

    result = await run_check(office, ticket, repo)

    assert seen["tree"] == before
    assert seen["cwd"] == await scratch_of(office, ticket)
    assert result.status == "passed", result.summary


async def test_ac1_added_and_deleted_code_files_stay_as_committed_in_the_ticket_worktree(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await repo_project(office, tmp_path, profile={"test": make_cmd(tmp_path, "tests/check.py")})
    repo = Path(project.path)
    git(repo, "branch", "-M", "main")
    (repo / "src/old.py").write_text("OLD = 1\n", encoding="utf-8")
    commit_all(repo, "base")
    git(repo, "checkout", "-q", "-b", "t/x")
    (repo / "src/old.py").unlink()
    (repo / "src/new.py").write_text("NEW = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/check.py").write_text("import sys; sys.path.insert(0, 'src')\nimport new\n", encoding="utf-8")
    commit_all(repo)
    ticket = await build_ticket(office, project)
    before = tree_state(repo)
    seen = watch_tests(office, monkeypatch, repo)

    result = await run_check(office, ticket, repo)

    assert seen["tree"] == before
    assert result.status == "passed", result.summary  # new.py is gone in the mutant only


async def test_ac1_dirty_ticket_worktree_is_skipped_without_a_scratch_worktree(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    (repo / "src/app.py").write_text("def total(x):\n    return 7\n", encoding="utf-8")

    result = await run_check(office, ticket, repo)

    assert result.status == "skipped"
    assert (repo / "src/app.py").read_text(encoding="utf-8") == "def total(x):\n    return 7\n"
    assert not (await scratch_of(office, ticket)).exists()


@pytest.mark.parametrize(
    ("test", "profile", "status"),
    [
        (GOOD, None, "passed"),
        ("assert True\n", None, "failed"),
        (GOOD, {"test": [sys.executable, "-c", "import time; time.sleep(60)"], "timeouts": {"test": 1}}, "skipped"),
    ],
    ids=["red-on-mutant", "green-on-mutant", "timeout"],
)
async def test_ac2_scratch_worktree_is_removed_after_the_check(office: Office, tmp_path: Path, test: str, profile: dict | None, status: str) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=test, profile=profile)

    result = await run_check(office, ticket, repo)

    assert result.status == status, result.summary
    assert not (await scratch_of(office, ticket)).exists()
    assert ".mutant-" not in git(repo, "worktree", "list", "--porcelain")


async def test_ac3_cancelled_check_leaves_the_ticket_at_head_and_removes_the_scratch(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    before = tree_state(repo)
    started = asyncio.Event()

    async def hang(argv, cwd, **kw):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(office.stages.checks, "run_tests", hang)
    task = asyncio.create_task(run_check(office, ticket, repo))
    await asyncio.wait_for(started.wait(), 30)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert tree_state(repo) == before
    assert not (await scratch_of(office, ticket)).exists()
    assert ".mutant-" not in git(repo, "worktree", "list", "--porcelain")


async def test_ac3_test_command_that_raises_fails_the_check_and_removes_the_scratch(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)

    async def broken(argv, cwd, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(office.stages.checks, "run_tests", broken)

    result = await run_check(office, ticket, repo)

    assert result.status == "failed"
    assert "lệnh test ném lỗi: OSError: disk full" in result.summary
    assert not (await scratch_of(office, ticket)).exists()


async def test_ac4_leftover_scratch_worktree_is_removed_at_start(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    leftover = office.settings.workspaces_dir / ".mutant-AO-1"
    git(repo, "worktree", "add", "--detach", str(leftover), "HEAD")

    await office.workspace_care.drop_leftovers()

    assert not leftover.exists()
    assert ".mutant-AO-1" not in git(repo, "worktree", "list", "--porcelain")


async def test_ac4_ticket_worktree_next_to_a_leftover_is_kept(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    ticket_ws = office.settings.workspaces_dir / "AO-1"
    git(repo, "worktree", "add", "--detach", str(ticket_ws), "HEAD")
    git(repo, "worktree", "add", "--detach", str(office.settings.workspaces_dir / ".mutant-AO-1"), "HEAD")

    await office.workspace_care.drop_leftovers()

    assert (ticket_ws / "src/app.py").read_text(encoding="utf-8") == DOUBLE
    assert "AO-1" in git(repo, "worktree", "list", "--porcelain")


async def test_ac5_summary_names_the_test_files_that_ran(office: Office, tmp_path: Path) -> None:
    runner = make_cmd(tmp_path)
    project = await repo_project(office, tmp_path, profile={"test": runner, "test_changed": [*runner, "{tests}"]})
    repo = Path(project.path)
    git(repo, "branch", "-M", "main")
    git(repo, "checkout", "-q", "-b", "t/x")
    (repo / "src/pricing.py").write_text("def price(x):\n    return x * 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    check = "import sys; sys.path.insert(0, 'src')\nfrom pricing import price\nassert price(2) == 4\n"
    (repo / "tests/test_pricing.py").write_text(check, encoding="utf-8")
    (repo / "tests/test_cart.py").write_text(check, encoding="utf-8")
    commit_all(repo)
    ticket = await build_ticket(office, project)

    result = await run_check(office, ticket, repo)

    assert "tests/test_cart.py, tests/test_pricing.py" in result.summary


async def test_ac5_summary_says_the_whole_suite_ran(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD, profile={"test_scope": "all"})

    result = await run_check(office, ticket, repo)

    assert "toàn bộ test" in result.summary
