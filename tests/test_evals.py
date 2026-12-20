"""The eval suite (AO-32): cases from real closed tickets, run in a temporary office by a fake AI, graded with hidden
tests and the files that must change."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

from mimions.__main__ import build_parser, cmd_eval
from mimions.domain.evalcase import EvalCaseError, EvalResult, format_table, load_case
from mimions.domain.run import TurnResult, TurnStatus, Usage
from mimions.domain.stage import StageDef, StageTemplate
from mimions.domain.work import Interaction, InteractionKind
from mimions.services.evals import EvalConfig, EvalRunner, people_answer

from .fakes import FakeRuntime, TurnCtx
from .seed import IDENT, build_repo, git

REPO_CASES = Path(__file__).resolve().parents[1] / "evals" / "cases"

REFUND_BASE = '''def refund_allowed(days: int) -> bool:
    return 0 <= days <= 30
'''
REFUND_FIX = '''def refund_allowed(days: int, vip: bool = False) -> bool:
    return 0 <= days <= (60 if vip else 30)
'''
REFUND_WRONG = '''def refund_allowed(days: int, vip: bool = False) -> bool:
    return 0 <= days <= 30
'''
HIDDEN_TEST = '''from shop.refund import refund_allowed


def test_vip_within_60_days():
    assert refund_allowed(45, vip=True)


def test_regular_after_30_days():
    assert not refund_allowed(31)
'''
VIP_TEST = "tests/test_refund_vip.py::test_vip_within_60_days"
REGULAR_TEST = "tests/test_refund_vip.py::test_regular_after_30_days"
# The office's flow with only the checks a fake AI can satisfy: what is under test is the eval, not the checks.
LIGHT_CODE = StageTemplate(
    name="code",
    stages=[
        StageDef(id="understand", outputs=["requirements"], checks=["outputs"], gate="requirement"),
        StageDef(id="plan", outputs=["plan"], checks=["outputs"], gate="plan"),
        StageDef(id="build", outputs=["handoff"], checks=["outputs"]),
        StageDef(id="pr", checks=["pr_linked"], gate="merge"),
    ],
)


@dataclass
class StoppableRuntime(FakeRuntime):
    """A fake runtime whose cancel ends the turn it holds, as the real one kills its process."""

    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    async def cancel(self, run_id: str) -> None:
        self.cancelled.set()


@dataclass
class Sample:
    source: Path
    base: str
    fix: str


@pytest.fixture
def sample(tmp_path: Path) -> Sample:
    """A repo with the commit before the fix (base) and the fix with its test."""
    repo = build_repo(
        tmp_path / "shop",
        {
            "pytest.ini": "[pytest]\npythonpath = src\n",
            "src/shop/__init__.py": "",
            "src/shop/refund.py": REFUND_BASE,
            "README.md": "Shop\n",
        },
    )
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src/shop/refund.py").write_text(REFUND_FIX, encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/test_refund_vip.py").write_text(HIDDEN_TEST, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, *IDENT, "commit", "-q", "-m", "vip refunds")
    return Sample(repo, base, git(repo, "rev-parse", "HEAD"))


def write_case(folder: Path, name: str, sample: Sample, **overrides: object) -> Path:
    data: dict[str, object] = {
        "title": "VIP được hoàn tiền trong 60 ngày",
        "description": "Khách VIP được hoàn tiền trong 60 ngày, khách thường vẫn 30 ngày. Hàm: shop.refund.refund_allowed.",
        "repo": str(sample.source),
        "base_commit": sample.base,
        "fix_commit": sample.fix,
        "tests": [VIP_TEST, REGULAR_TEST],
        "must_change": ["src/shop/refund.py"],
        "test_command": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
    }
    data.update(overrides)
    data = {k: v for k, v in data.items() if v is not None}
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def config(tmp_path: Path, **overrides: object) -> EvalConfig:
    values: dict[str, object] = {"template": LIGHT_CODE, "poll_s": 0.05, "tmp_root": tmp_path / "evals"}
    values.update(overrides)
    return EvalConfig(**values)


def finished(ctx: TurnCtx, cost_usd: float = 0.0) -> TurnResult:
    return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}", usage=Usage(input_tokens=100, output_tokens=20), cost_usd=cost_usd)


def understand(cost_usd: float = 0.0):
    async def script(ctx: TurnCtx) -> TurnResult:
        await ctx.office("doc_put", {"key": "requirements", "body": "AC-1: Given khách VIP, When 45 ngày, Then được hoàn.", "base_revision": None})
        await ctx.office("stage_complete", {"summary": "requirements"})
        return finished(ctx, cost_usd)

    return script


def plan(*, fail_first: bool = False):
    async def script(ctx: TurnCtx) -> TurnResult:
        if fail_first:
            await ctx.office("stage_complete", {"summary": "chưa có plan"})
        await ctx.office("doc_put", {"key": "plan", "body": "Thêm tham số vip.", "base_revision": None})
        await ctx.office("stage_complete", {"summary": "plan"})
        return finished(ctx)

    return script


def build(source: str, *, commit: bool = True, fail_first: bool = False, seen: list[str] | None = None):
    async def script(ctx: TurnCtx) -> TurnResult:
        if seen is not None:
            seen.append(git(ctx.spec.cwd, "log", "--all", "--format=%H"))
            seen.append(git(ctx.spec.cwd, "remote"))
            seen.append(str((ctx.spec.cwd / "tests/test_refund_vip.py").exists()))
        (ctx.spec.cwd / "src/shop/refund.py").write_text(source, encoding="utf-8")
        if commit:
            git(ctx.spec.cwd, "add", "-A")
            git(ctx.spec.cwd, *IDENT, "commit", "-q", "-m", "vip")
        if fail_first:
            await ctx.office("stage_complete", {"summary": "chưa có handoff"})
        await ctx.office("doc_put", {"key": "handoff", "body": "Thêm vip.", "base_revision": None})
        await ctx.office("stage_complete", {"summary": "build"})
        return finished(ctx)

    return script


def whole_flow(source: str = REFUND_FIX, **build_options: object) -> list:
    return [understand(), plan(), build(source, **build_options)]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---- AC-1: the format of a case -----------------------------------------------------------------------


def test_ac1_load_case_with_every_field_reads_commit_description_and_criteria(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip-refund", sample)

    case = load_case(path)

    assert (case.id, case.base_commit, case.fix_commit) == ("vip-refund", sample.base, sample.fix)
    assert case.description.startswith("Khách VIP được hoàn tiền trong 60 ngày")
    assert case.tests == [VIP_TEST, REGULAR_TEST]
    assert case.must_change == ["src/shop/refund.py"]


async def test_ac1_case_without_base_commit_stops_before_any_turn_and_names_file_and_field(tmp_path: Path, sample: Sample) -> None:
    good = write_case(tmp_path / "cases", "good", sample)
    bad = write_case(tmp_path / "cases", "no-base", sample, base_commit=None)
    runtime = FakeRuntime(scripts=whole_flow())

    with pytest.raises(EvalCaseError, match=r"no-base\.yaml.*base_commit"):
        await EvalRunner(config(tmp_path), runtime).run_files([good, bad])

    assert runtime.specs == []


async def test_ac1_eval_command_on_a_folder_with_a_case_without_description_exits_1_naming_file_and_field(
    tmp_path: Path, sample: Sample, capsys
) -> None:
    write_case(tmp_path / "cases", "good", sample)
    write_case(tmp_path / "cases", "no-description", sample, description=None)

    code = await cmd_eval(build_parser().parse_args(["eval", str(tmp_path / "cases")]))

    assert code == 1
    assert "no-description.yaml: thiếu hoặc rỗng trường description" in capsys.readouterr().out


def test_ac1_case_with_empty_tests_and_must_change_is_rejected_as_missing_criteria(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "empty", sample, tests=[], must_change=[])

    with pytest.raises(EvalCaseError) as error:
        load_case(path)

    assert "empty.yaml" in str(error.value)
    assert "tests" in str(error.value)
    assert "must_change" in str(error.value)


# ---- AC-2: the table ---------------------------------------------------------------------------------


async def test_ac2_two_valid_cases_give_a_table_of_two_rows(tmp_path: Path, sample: Sample) -> None:
    first = write_case(tmp_path / "cases", "vip-a", sample)
    second = write_case(tmp_path / "cases", "vip-b", sample)
    runtime = FakeRuntime(scripts=whole_flow() + whole_flow())

    results = await EvalRunner(config(tmp_path), runtime).run_files([first, second])
    table = format_table(results).splitlines()

    assert table[0] == "| Ca | Kết quả | USD | Giây | Vòng check | Lý do |"
    assert len(table) == 4
    assert table[2].startswith("| vip-a | qua | 0.00 | ")
    assert table[3].startswith("| vip-b | qua | 0.00 | ")
    assert table[2].endswith(" | 1 |  |")


async def test_ac2_checks_passing_at_every_first_stage_complete_count_one_round(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow())

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert result.check_rounds == 1


async def test_ac2_one_failed_check_in_plan_and_one_in_build_count_three_rounds(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=[understand(), plan(fail_first=True), build(REFUND_FIX, fail_first=True)])

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert result.check_rounds == 3


def test_ac2_table_row_shows_cost_seconds_and_reason() -> None:
    result = EvalResult(case="vip", passed=False, cost_usd=1.234, seconds=61.6, check_rounds=2, reason="test fail: tests/a.py::test_b", stage="build")

    row = format_table([result]).splitlines()[2]

    assert row == "| vip | không | 1.23 | 62 | 2 | test fail: tests/a.py::test_b |"


# ---- AC-3 / AC-4: grading ------------------------------------------------------------------------------


async def test_ac3_committed_right_fix_passes(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow(REFUND_FIX))

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert (result.passed, result.reason) == (True, "")


async def test_ac3_right_fix_left_uncommitted_still_counts_as_changed(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow(REFUND_FIX, commit=False))

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert (result.passed, result.reason) == (True, "")


async def test_ac4_wrong_logic_fails_and_names_the_failing_test(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow(REFUND_WRONG))

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert result.passed is False
    assert result.reason == f"test fail: {VIP_TEST}"


async def test_ac4_hidden_tests_pass_but_unchanged_must_change_file_fails_and_names_it(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample, must_change=["src/shop/refund.py", "README.md"])
    runtime = FakeRuntime(scripts=whole_flow(REFUND_FIX))

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert result.passed is False
    assert result.reason == "file chưa đổi: README.md"


# ---- AC-5: caps ------------------------------------------------------------------------------------------


async def test_ac5_cost_just_under_the_cap_is_graded_as_usual(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=[understand(cost_usd=2.99), plan(), build(REFUND_FIX)])

    [result] = await EvalRunner(config(tmp_path, cost_cap_usd=3.0), runtime).run_files([path])

    assert (result.passed, result.cost_usd) == (True, 2.99)


async def test_ac5_cost_at_the_cap_stops_the_case_and_the_next_case_runs(tmp_path: Path, sample: Sample) -> None:
    first = write_case(tmp_path / "cases", "costly", sample)
    second = write_case(tmp_path / "cases", "next", sample)
    runtime = FakeRuntime(scripts=[understand(cost_usd=3.0), *whole_flow()])

    results = await EvalRunner(config(tmp_path, cost_cap_usd=3.0), runtime).run_files([first, second])

    assert [(r.case, r.passed) for r in results] == [("costly", False), ("next", True)]
    assert results[0].reason == "vượt trần: chi phí 3.00/3.00 USD"


async def test_ac5_time_over_the_cap_stops_the_case_and_the_next_case_runs(tmp_path: Path, sample: Sample) -> None:
    first = write_case(tmp_path / "cases", "slow", sample)
    second = write_case(tmp_path / "cases", "next", sample)
    runtime = StoppableRuntime(scripts=[])

    async def held(ctx: TurnCtx) -> TurnResult:
        await runtime.cancelled.wait()
        return TurnResult(status=TurnStatus.CANCELLED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts += [held, *whole_flow()]

    results = await EvalRunner(config(tmp_path, time_cap_s=1.0), runtime).run_files([first, second])

    assert [r.case for r in results] == ["slow", "next"]
    assert (results[0].passed, results[0].reason) == (False, "vượt trần: thời gian 1 giây")


async def test_ac4_build_failing_its_checks_up_to_the_round_limit_fails_at_once_naming_the_stage(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)

    async def build_without_handoff(ctx: TurnCtx) -> TurnResult:
        for _ in range(3):
            await ctx.office("stage_complete", {"summary": "chưa có handoff"})
        return finished(ctx)

    runtime = FakeRuntime(scripts=[understand(), plan(), build_without_handoff])

    [result] = await EvalRunner(config(tmp_path, time_cap_s=60.0), runtime).run_files([path])

    assert (result.passed, result.reason) == (False, "hết vòng check ở giai đoạn build (3 vòng)")


def test_ac5_a_question_to_a_colleague_gets_an_answer_so_the_case_does_not_wait_for_the_cap() -> None:
    card = Interaction(id="ix_1", kind=InteractionKind.ASK_COLLEAGUE, ticket_id=1, payload={"to": "Lan", "question": "Dùng bảng nào?"})

    response = people_answer(card)

    assert response == {"answer": "Không có đồng nghiệp nào trong eval: tự quyết theo đề xuất của bạn.", "answered_by": "eval"}


# ---- AC-6 / AC-7: isolation ---------------------------------------------------------------------------


async def test_ac6_ai_sees_neither_the_fix_commit_nor_the_hidden_test(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    seen: list[str] = []
    runtime = FakeRuntime(scripts=whole_flow(REFUND_FIX, seen=seen))

    await EvalRunner(config(tmp_path), runtime).run_files([path])

    history, _remotes, hidden_present = seen
    assert sample.fix not in history
    assert sample.base in history
    assert hidden_present == "False"


async def test_ac6_eval_leaves_home_source_repo_untouched_and_removes_its_temp_folder(tmp_path: Path, sample: Sample, monkeypatch) -> None:
    home = tmp_path / "home"
    (home / "secrets").mkdir(parents=True)
    (home / "secrets/telegram_token").write_text("123:telegram", encoding="utf-8")
    (home / "office.db").write_bytes(b"real office data")
    monkeypatch.setenv("MIMIONS_HOME", str(home))
    before = (digest(home / "secrets/telegram_token"), digest(home / "office.db"), git(sample.source, "rev-parse", "HEAD"))
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow())

    await EvalRunner(config(tmp_path), runtime).run_files([path])

    after = (digest(home / "secrets/telegram_token"), digest(home / "office.db"), git(sample.source, "rev-parse", "HEAD"))
    assert after == before
    assert git(sample.source, "status", "--porcelain") == ""
    assert sorted(p.name for p in home.iterdir()) == ["office.db", "secrets"]
    assert list((tmp_path / "evals").iterdir()) == []


async def test_ac7_no_new_branch_in_source_and_clone_has_no_remote(tmp_path: Path, sample: Sample) -> None:
    branches = git(sample.source, "branch", "-a", "--format=%(refname)")
    path = write_case(tmp_path / "cases", "vip", sample)
    seen: list[str] = []
    runtime = FakeRuntime(scripts=whole_flow(REFUND_FIX, seen=seen))

    await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert git(sample.source, "branch", "-a", "--format=%(refname)") == branches
    assert seen[1] == ""


async def test_ac7_build_passing_its_checks_stops_at_the_eval_gate_not_pr(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)
    runtime = FakeRuntime(scripts=whole_flow())

    [result] = await EvalRunner(config(tmp_path), runtime).run_files([path])

    assert (result.stage, result.gate) == ("build", "eval")


# ---- AC-8: the cases of this repo -----------------------------------------------------------------------


def test_ac8_repo_has_5_to_10_valid_cases() -> None:
    paths = sorted(REPO_CASES.glob("*.yaml"))

    cases = [load_case(p) for p in paths]

    assert 5 <= len(cases) <= 10


async def test_ac8_verify_reports_a_case_whose_hidden_test_already_passes_at_base(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "already", sample, tests=[REGULAR_TEST])

    [report] = await EvalRunner(config(tmp_path)).verify_files([path])

    assert report.ok is False
    assert report.reason == f"test ẩn đã qua ở commit gốc: {REGULAR_TEST}"


async def test_ac8_verify_accepts_a_case_failing_at_base_and_passing_at_fix(tmp_path: Path, sample: Sample) -> None:
    path = write_case(tmp_path / "cases", "vip", sample)

    [report] = await EvalRunner(config(tmp_path)).verify_files([path])

    assert (report.ok, report.reason) == (True, "")


async def test_ac8_eval_verify_command_on_a_folder_prints_each_case_and_exits_0(tmp_path: Path, sample: Sample, capsys) -> None:
    write_case(tmp_path / "cases", "vip", sample)

    code = await cmd_eval(build_parser().parse_args(["eval", "--verify", str(tmp_path / "cases")]))

    assert code == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "vip: hợp lệ"
