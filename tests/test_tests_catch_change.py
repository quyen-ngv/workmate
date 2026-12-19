"""SELF-9: tests_catch_change puts the changed code back to the merge base, runs the tests once, and restores HEAD."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.stage import default_templates
from mimions.services import checks as checks_mod
from mimions.services.checks import CheckContext, CheckResult, no_red_reason

from .seed import seed_db
from .test_quality import build_ticket, git, repo_project

# the project's test command: runs the repo's own test file with plain python, exit 1 when an assert fails
RUNNER = "import runpy, sys\nsys.dont_write_bytecode = True  # the tree must stay clean\nfor f in sys.argv[1:]:\n    runpy.run_path(f)\n"


@pytest.fixture
async def office(tmp_path):
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


def make_cmd(tmp_path: Path, *files: str) -> list[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    runner = tmp_path / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    return [sys.executable, str(runner), *files]


def commit_all(repo: Path, message: str = "change") -> None:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


async def setup(office: Office, tmp_path: Path, *, code: str | None, test: str | None, profile: dict | None = None, handoff: str = "x"):
    """A ticket on a branch off main that changed src/app.py and/or added tests/check.py (committed)."""
    project = await repo_project(office, tmp_path, profile={"test": make_cmd(tmp_path, "tests/check.py"), **(profile or {})})
    repo = Path(project.path)
    git(repo, "branch", "-M", "main")
    git(repo, "checkout", "-q", "-b", "t/x")
    if code is not None:
        (repo / "src/app.py").write_text(code, encoding="utf-8")
    if test is not None:
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests/check.py").write_text(test, encoding="utf-8")
    commit_all(repo)
    ticket_id = await build_ticket(office, project)
    await office.tickets.put_document(ticket_id, "handoff", handoff, author="Mimions", base_revision=1)
    return ticket_id, repo


async def run_check(office: Office, ticket_id: int, repo: Path, repo_test: str = "passed") -> CheckResult:
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage("build")
    srun = await office.stages.ensure_run(ticket)
    results = [CheckResult(id="repo:test", status=repo_test, summary="x")]
    project = await office.projects.get(ticket.project_id)
    docs = {d.key: d.body for d in await office.tickets.list_documents(ticket.id)}
    ctx = CheckContext(office, ticket, stage, srun, repo, project, None, docs, results=results)
    return await checks_mod.check_tests_catch_change(ctx)


def snapshot(repo: Path) -> tuple[str, str, str]:
    files = "".join(hashlib.sha1(p.read_bytes()).hexdigest() for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.parts)
    return git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"), files


GOOD = "import sys; sys.path.insert(0, 'src')\nfrom app import total\nassert total(2) == 4\n"
DOUBLE = "def total(x):\n    return x * 2\n"


async def test_ac1_red_on_old_code_passes_with_exit_code(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    result = await run_check(office, ticket, repo)
    assert result.status == "passed", result.summary
    assert result.data["exit"] == 1 and "exit 1" in result.summary


async def test_ac1_any_nonzero_exit_below_124_is_red(office: Office, tmp_path: Path) -> None:
    test = "import sys; sys.path.insert(0, 'src')\nfrom app import total\nsys.exit(2 if total(2) == 2 else 0)\n"
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=test)
    result = await run_check(office, ticket, repo)
    assert result.status == "passed" and result.data["exit"] == 2


async def test_ac2_assert_true_fails(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test="assert True\n")
    result = await run_check(office, ticket, repo)
    assert result.status == "failed"
    assert "test vẫn qua khi bỏ phần code thay đổi" in result.summary and "không cần test đỏ" in result.summary


async def test_ac2_test_that_calls_without_assert_fails(office: Office, tmp_path: Path) -> None:
    test = "import sys; sys.path.insert(0, 'src')\nfrom app import total\ntotal(2)\n"
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=test)
    assert (await run_check(office, ticket, repo)).status == "failed"


async def test_ac3_tree_is_back_after_red_run(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    before = snapshot(repo)
    await run_check(office, ticket, repo)
    assert snapshot(repo) == before
    assert git(repo, "status", "--porcelain") == ""


async def test_ac3_tree_is_back_after_green_timeout_and_crash(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test="assert True\n")
    before = snapshot(repo)
    await run_check(office, ticket, repo)
    assert snapshot(repo) == before
    real = checks_mod.run_argv

    async def timeout(argv, cwd, **kw):
        return (124, "timeout", 0.0) if argv[0] == sys.executable else await real(argv, cwd, **kw)

    monkeypatch.setattr(checks_mod, "run_argv", timeout)
    assert (await run_check(office, ticket, repo)).status == "skipped"
    assert snapshot(repo) == before

    async def boom(argv, cwd, **kw):
        if argv[0] == sys.executable:
            raise RuntimeError("boom")
        return await real(argv, cwd, **kw)

    monkeypatch.setattr(checks_mod, "run_argv", boom)
    result = await run_check(office, ticket, repo)
    assert result.status == "failed" and "boom" in result.summary
    assert snapshot(repo) == before


async def test_ac3_tree_is_back_when_the_check_is_cancelled_mid_run(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AO-9 (19/12): the watchdog stopped the run while the mutant suite ran; the tree was left at the merge base."""
    import asyncio

    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    before = snapshot(repo)
    real = checks_mod.run_argv
    started = asyncio.Event()

    async def hang(argv, cwd, **kw):
        if argv[0] == sys.executable:
            started.set()
            await asyncio.sleep(3600)
        return await real(argv, cwd, **kw)

    monkeypatch.setattr(checks_mod, "run_argv", hang)
    task = asyncio.create_task(run_check(office, ticket, repo))
    await asyncio.wait_for(started.wait(), 30)
    assert (repo / "src/app.py").exists() is False or snapshot(repo) != before  # the mutant is in place
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert snapshot(repo) == before
    assert git(repo, "status", "--porcelain") == ""


async def test_ac3_a_mutant_that_cannot_be_made_is_failed_not_judged(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test="assert True\n")
    real = checks_mod.run_argv

    async def no_checkout(argv, cwd, **kw):
        return (1, "locked", 0.0) if argv[:3] == ["git", "checkout", argv[2]] and argv[2] != "HEAD" else await real(argv, cwd, **kw)

    monkeypatch.setattr(checks_mod, "run_argv", no_checkout)
    result = await run_check(office, ticket, repo)
    assert result.status == "failed" and "không đặt được" in result.summary


async def test_ac4_exempt_line_with_reason_passes_with_warning(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test="assert True\n", handoff="không cần test đỏ: refactor thuần, hành vi không đổi")
    result = await run_check(office, ticket, repo)
    assert result.status == "passed"
    assert "⚠️" in result.summary and "refactor thuần, hành vi không đổi" in result.summary


def test_ac4_reason_is_cut_and_decorations_are_accepted() -> None:
    assert len(no_red_reason("không cần test đỏ: " + "a" * 300) or "") == 200
    assert no_red_reason("- **Không cần test đỏ:** rename") == "rename"
    assert no_red_reason("Không cần test đỏ : lý do `x`") == "lý do `x`"
    # BR-5: a line of its own; the phrase inside a sentence or the prompt's placeholder is not an exemption
    assert no_red_reason("Tôi sẽ ghi 'không cần test đỏ: vì sao' nếu cần") is None
    assert no_red_reason("không cần test đỏ: <lý do>") is None


async def test_ac5_red_run_with_exempt_line_still_reports_exit(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD, handoff="không cần test đỏ: vì sao đó")
    result = await run_check(office, ticket, repo)
    assert result.status == "passed" and "exit 1" in result.summary and "⚠️" not in result.summary


async def test_ac5_empty_reason_is_not_an_exemption(office: Office, tmp_path: Path) -> None:
    for line in ("không cần test đỏ:", "không cần test đỏ:   "):
        assert no_red_reason(line) is None
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test="assert True\n", handoff="không cần test đỏ:   ")
    assert (await run_check(office, ticket, repo)).status == "failed"


async def test_ac6_dirty_tree_is_skipped_and_untouched(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    (repo / "src/app.py").write_text("def total(x):\n    return 7\n", encoding="utf-8")
    assert (await run_check(office, ticket, repo)).status == "skipped"
    assert (repo / "src/app.py").read_text(encoding="utf-8").endswith("return 7\n")
    (repo / "src/app.py").write_text(DOUBLE, encoding="utf-8")
    (repo / "scratch.txt").write_text("u", encoding="utf-8")
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and "chưa sạch" in result.summary
    assert (repo / "scratch.txt").exists()


async def test_ac6_clean_tree_runs(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    assert (await run_check(office, ticket, repo)).status != "skipped"


async def test_ac7_only_tests_changed_is_skipped(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=None, test=GOOD)
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and "không có file code" in result.summary


async def test_ac7_only_code_changed_is_skipped(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=None, profile={"test": [sys.executable, "-c", "pass"]})
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and "không có file test" in result.summary


async def test_ac8_skipped_without_test_command_repo_test_or_git(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    assert (await run_check(office, ticket, repo, repo_test="failed")).status == "skipped"
    assert (await run_check(office, ticket, tmp_path / "nowhere")).status == "skipped"
    project = await office.projects.get((await office.tickets.get(ticket)).project_id)
    await office.projects.configure(project.id, profile={"build": [sys.executable, "-c", "pass"]})
    # configure replaces the profile: no `test` command left
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and "lệnh test" in result.summary


async def test_ac9_changed_added_deleted_and_renamed_files(office: Office, tmp_path: Path) -> None:
    project = await repo_project(office, tmp_path)
    repo = Path(project.path)
    git(repo, "branch", "-M", "main")
    (repo / "src/old.py").write_text("OLD = 1\n", encoding="utf-8")
    (repo / "src/moved.py").write_text("MOVED = 1\n", encoding="utf-8")
    commit_all(repo, "base files")
    git(repo, "checkout", "-q", "-b", "t/x")
    (repo / "src/old.py").unlink()  # deleted by the branch
    (repo / "src/new.py").write_text("NEW = 1\n", encoding="utf-8")  # added
    (repo / "src/moved.py").rename(repo / "src/renamed.py")  # a rename is delete + add
    (repo / "src/app.py").write_text(DOUBLE, encoding="utf-8")
    (repo / "tests").mkdir()
    probe = (
        "import pathlib, sys\nroot = pathlib.Path('src')\n"
        "state = sorted(p.name for p in root.glob('*.py'))\n"
        "pathlib.Path(sys.argv[1]).write_text(repr(state) + root.joinpath('app.py').read_text())\n"
    )
    out = tmp_path / "seen.txt"
    (repo / "tests/check.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repo)
    ticket_id = await build_ticket(office, project)
    await office.projects.configure(project.id, profile={"test": [sys.executable, "-c", probe, str(out)]})
    before = snapshot(repo)
    await run_check(office, ticket_id, repo)
    seen = out.read_text(encoding="utf-8")
    assert "['app.py', 'moved.py', 'old.py']" in seen  # new/renamed absent, old/moved back
    assert "return x * 2" not in seen  # the merge-base app.py
    assert snapshot(repo) == before


@pytest.mark.parametrize("code", [124, 127])
async def test_ac10_exit_124_and_127_are_skipped(office: Office, tmp_path: Path, code: int) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD, profile={"test": [sys.executable, "-c", f"import sys; sys.exit({code})"]})
    before = snapshot(repo)
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and str(code) in result.summary
    assert snapshot(repo) == before


async def test_ac11_test_glob_of_the_profile_is_respected(office: Office, tmp_path: Path) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    # default globs: tests/check.py is a test, src/app.py is code -> runs
    assert (await run_check(office, ticket, repo)).status == "passed"
    project = await office.projects.get((await office.tickets.get(ticket)).project_id)
    await office.projects.configure(project.id, profile={"test": make_cmd(tmp_path, "tests/check.py"), "test_glob": ["spec/**"]})
    # with spec/** only, tests/check.py is code and there is no test file in the diff
    result = await run_check(office, ticket, repo)
    assert result.status == "skipped" and "không có file test" in result.summary


def test_ac12_build_stage_lists_the_check_after_repo_test_and_quick_does_not() -> None:
    templates = default_templates()
    ids = templates["code"].stage("build").checks
    assert ids.index("repo:test") < ids.index("coverage_changed_lines") < ids.index("tests_catch_change") < ids.index("review_clean")
    quick = templates["quick"]
    assert all("tests_catch_change" not in s.checks for s in quick.stages)
    from mimions.engine import prompt_pack

    assert "không cần test đỏ" in Path(prompt_pack.__file__).read_text(encoding="utf-8")


async def test_ac12_skipped_when_main_is_not_synced(office: Office, tmp_path: Path) -> None:
    ticket_id, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("m", encoding="utf-8")
    commit_all(repo, "main moves")
    git(repo, "checkout", "-q", "t/x")
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage("build")
    srun = await office.stages.ensure_run(ticket)
    # main_synced fails on a worktree that is not clean: the later check is skipped with the sync reason
    (repo / "dirty.txt").write_text("d", encoding="utf-8")
    results = await office.stages.checks.run(ticket, stage, srun, workspace=repo, run_id=None, only=["main_synced", "tests_catch_change"])
    assert [r.status for r in results] == ["failed", "skipped"]
    assert checks_mod.NOT_SYNCED in results[1].summary
    subprocess.run(["git", "-C", str(repo), "status"], check=True, capture_output=True)


async def test_coverage_is_scored_on_the_new_code_not_on_the_mutant_run(office: Office, tmp_path: Path) -> None:
    """The mutant run writes the project's coverage report again, for the old code: coverage must be read before it."""
    ticket_id, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    cover = tmp_path / "cover.py"
    cover.write_text(
        "import pathlib, runpy\n"
        "new = 'x * 2' in pathlib.Path('src/app.py').read_text(encoding='utf-8')\n"
        "pathlib.Path('cov.info').write_text(f'SF:src/app.py\\nDA:2,{int(new)}\\nend_of_record\\n', encoding='utf-8')\n"
        "runpy.run_path('tests/check.py')\n",
        encoding="utf-8",
    )
    (repo / ".git/info/exclude").write_text("cov.info\n__pycache__/\n", encoding="utf-8")
    ticket = await office.tickets.get(ticket_id)
    await office.projects.configure(ticket.project_id, profile={"test": [sys.executable, str(cover)], "coverage": {"path": "cov.info", "kind": "lcov"}})
    template = await office.stages.template_of(ticket)
    wanted = ("repo:test", "tests_catch_change", "coverage_changed_lines")
    order = [c for c in default_templates()["code"].stage("build").checks if c in wanted]
    srun = await office.stages.ensure_run(ticket)
    results = await office.stages.checks.run(ticket, template.stage("build"), srun, workspace=repo, run_id=None, only=order)
    assert {r.id: r.status for r in results} == dict.fromkeys(wanted, "passed"), [(r.id, r.summary) for r in results]
