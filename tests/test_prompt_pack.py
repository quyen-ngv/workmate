"""The build and pr stage prompts: who runs the whole test suite (SI-3, SI-5)."""

from __future__ import annotations

import re

import pytest

from mimions.domain.directives import Directive
from mimions.domain.org import Actor
from mimions.domain.run import WakeRequest, WakeSource
from mimions.domain.stage import StageRun, default_templates
from mimions.domain.work import Ticket
from mimions.engine import prompt_pack

OLD = "run the project's build/test/lint"
NO_RERUN = "Do not run the test suite again"
REVIEW_BULLET = '- When woken with review comments ("Review mới trên PR")'


def _prompt(template_name: str, office_runs_tests: bool, stage_id: str = "build") -> prompt_pack.StagePrompt:
    template = default_templates()[template_name]
    stage = template.stage(stage_id)
    assert stage is not None
    return prompt_pack.build(
        actor=Actor(id="copilot", position_id="ai-engineer", name="Mimions"),
        ticket=Ticket(id=1, key="SI-3", title="t"),
        template=template,
        stage=stage,
        stage_run=StageRun(id=1, ticket_id=1, stage=stage_id, attempt=1, started_at=""),
        language="Vietnamese",
        team_name=None,
        project_line="",
        dossier="",
        guidelines=[],
        memories=[],
        skills=[],
        wake=WakeRequest(id=1, actor_id="copilot", source=WakeSource.ASSIGNMENT),
        resumed=False,
        answered=[],
        new_comments=[],
        changes=[],
        office_runs_tests=office_runs_tests,
    )


def _system(template_name: str, office_runs_tests: bool) -> str:
    return _prompt(template_name, office_runs_tests).system


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ac1_profile_with_test_runs_only_related_tests(template_name: str) -> None:
    system = _system(template_name, office_runs_tests=True)
    assert OLD not in system.lower()
    assert "only the tests for" in system
    assert "the office runs it at stage_complete" in system


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ac2_profile_without_test_keeps_running_the_suite(template_name: str) -> None:
    system = _system(template_name, office_runs_tests=False)
    assert OLD in system.lower()
    assert "only the tests for" not in system


def _pr_stage(template_name: str) -> str:
    return _prompt(template_name, office_runs_tests=True, stage_id="pr").parts["stage"]


def _split_review_bullet(stage: str) -> tuple[str, str]:
    """Return (the review-comment bullet, the guide without it)."""
    start = stage.index(REVIEW_BULLET)
    end = stage.find("\n- ", start)
    end = len(stage) if end == -1 else end
    return stage[start:end], stage[:start] + stage[end:]


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ac1_pr_guide_does_not_rerun_tests_while_code_unchanged(template_name: str) -> None:
    stage = _pr_stage(template_name)
    assert NO_RERUN in stage
    assert "handoff" in stage and "build stage" in stage
    assert f"{NO_RERUN} while the code has not changed since the build stage" in _flat(stage)


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ac2_pr_review_fix_runs_related_tests(template_name: str) -> None:
    bullet, _ = _split_review_bullet(_pr_stage(template_name))
    flat = _flat(bullet)
    assert "run only the tests related to what you changed" in flat
    assert "the office runs the whole suite at stage_complete" in flat
    assert flat.index("run only the tests") < flat.index("commit")
    assert NO_RERUN not in bullet


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ac3_pr_guide_outside_review_does_not_run_tests(template_name: str) -> None:
    _, rest = _split_review_bullet(_pr_stage(template_name))
    # apart from the warning itself and the review bullet, nothing tells the AI to run tests
    assert not re.search(r"(?i)\brun\b[^.\n]*\btests?\b", rest.replace(NO_RERUN, ""))


def test_ac1_base_says_run_long_commands_in_the_foreground() -> None:
    """SI-6: long commands run in the foreground, not in the background with a sleep loop waiting for them."""
    section = _system("code", office_runs_tests=True).split("# How you work", 1)[1].split("\n# ", 1)[0]
    how_you_work = " ".join(section.split())
    assert "Run long commands (tests, builds) in the foreground, one command per call" in how_you_work
    assert "never start them in the background and wait with a sleep/until/while loop" in how_you_work


def _stage(template_name: str, stage_id: str) -> str:
    return " ".join(_prompt(template_name, office_runs_tests=True, stage_id=stage_id).parts["stage"].split())


def test_ac11_stage_guides_mention_review_acs() -> None:
    """SI-16: each stage of the code workflow says what an AC tagged [review] needs there."""
    understand = _stage("code", "understand")
    assert 'Tag an AC "[review]" right after its id' in understand and "process, documents" in understand and "hard to automate" in understand
    assert '"Cách kiểm: …"' in understand and "At most half of the ACs may be [review]" in understand
    assert "Inside an AC never write another AC's id" in understand
    assert "An AC tagged [review] is mapped to how it will be checked by review instead of a test" in _stage("code", "plan")
    assert "An AC tagged [review] needs no test, but the AC table of the `handoff` must have a line with its id" in _stage("code", "build")
    for template_name in ("code", "quick"):  # the pr guide is shared: the bullet says "if any"
        assert "ACs tagged [review], if any: list them in the PR description with how each was checked" in _stage(template_name, "pr")
    # the quick workflow has no requirements: its scope and build guides do not mention [review]
    assert "[review]" not in _stage("quick", "scope") and "[review]" not in _stage("quick", "build")


HANDOFF_PARTS = "Write the document `handoff` with four parts only: main changes (a few lines), how to run and check, the AC table"
POINT_TO_HANDOFF = "When there is a `handoff`, the technical and tests sections keep their design and flow notes"


@pytest.mark.parametrize("template_name", ["code", "automation"])
def test_si35_ac1_build_handoff_has_four_parts(template_name: str) -> None:
    """SI-35: the handoff keeps the AC table the checks read, and no longer repeats the technical details."""
    build = _stage(template_name, "build")
    assert HANDOFF_PARTS in build
    assert "(one line per AC id → its test or how you checked it), known limits" in build
    # handoff_line takes the first line naming an AC, so AC ids stay out of the other parts (review F1)
    assert "Write AC ids only in the AC table: the checks take the first line that names an AC." in build
    assert "Technical details (design, flows, why) go in dossier section technical, not in the handoff." in build
    assert "what changed, how to run, how to test, AC → test map, known limits" not in build
    assert HANDOFF_PARTS not in _stage("quick", "build")  # the quick build writes no handoff, only a screenshot line


@pytest.mark.parametrize("template_name", ["code", "automation", "research", "doc"])
def test_si35_ac1_close_points_to_handoff_instead_of_copying(template_name: str) -> None:
    close = _stage(template_name, "close")
    assert "Complete every dossier section and the links." in close
    # the details live in the dossier, only the handoff's own content is summarized (review F2)
    assert f"{POINT_TO_HANDOFF} but do not copy its list of changes or its AC table: summarize them in a few lines and point to the handoff." in close


def test_si35_ac3_new_guides_only_where_they_apply() -> None:
    for template_name, stage_id in [("code", "understand"), ("code", "plan"), ("code", "pr"), ("quick", "scope"), ("quick", "pr")]:
        stage = _stage(template_name, stage_id)
        assert HANDOFF_PARTS not in stage and POINT_TO_HANDOFF not in stage
    assert POINT_TO_HANDOFF not in _stage("code", "build") and HANDOFF_PARTS not in _stage("code", "close")


CHECK_EDITS = "After a few edits of one file, run a syntax check"


def test_ac4_build_guides_say_check_after_a_few_edits_of_one_file() -> None:
    """SI-26: the build guides tell the AI to check a file it keeps editing instead of being stopped by the watchdog."""
    for template_name in ("code", "quick"):
        build = _stage(template_name, "build")
        assert CHECK_EDITS in build and "node --check" in build and "related tests" in build
    # only the build stage edits code: the other stages do not get the sentence
    assert CHECK_EDITS not in _stage("code", "plan") and CHECK_EDITS not in _stage("quick", "scope")
    for template_name in ("code", "quick"):
        assert CHECK_EDITS not in _stage(template_name, "pr")


CD1 = Directive(1, "Owner", "duyệt cổng requirement", "không dùng prompt()")


def _ao18(stage_id: str = "build", *, resumed: bool = False, directives: list[Directive] | None = None, requirements_rev: int | None = None) -> prompt_pack.StagePrompt:
    template = default_templates()["code"]
    stage = template.stage(stage_id)
    assert stage is not None
    return prompt_pack.build(
        actor=Actor(id="copilot", position_id="ai-engineer", name="Mimions"),
        ticket=Ticket(id=1, key="AO-18", title="t", description="owner/lead/dev"),
        template=template,
        stage=stage,
        stage_run=StageRun(id=1, ticket_id=1, stage=stage_id, attempt=1, started_at=""),
        language="Vietnamese",
        team_name=None,
        project_line="",
        dossier="",
        guidelines=[],
        memories=[],
        skills=[],
        wake=WakeRequest(id=1, actor_id="copilot", source=WakeSource.ASSIGNMENT),
        resumed=resumed,
        answered=[],
        new_comments=[],
        changes=[],
        directives=directives,
        requirements_rev=requirements_rev,
    )


def test_ao18_ac5_resumed_turn_keeps_directives() -> None:
    fresh, resumed = _ao18(directives=[CD1]), _ao18(resumed=True, directives=[CD1])
    line = '- CD-1 · Owner · duyệt cổng requirement: "không dùng prompt()"'
    assert line in resumed.system  # TC-9
    def block(p: prompt_pack.StagePrompt) -> str:
        return p.system[p.system.index("# Binding directives") : p.system.index("# Ticket")]

    assert block(fresh) == block(resumed) and "CD-n: <how you handled it>" in block(fresh)  # TC-10


def test_ao18_ac6_no_directive_no_block() -> None:
    assert "# Binding directives" not in _ao18(directives=[]).system


def test_ao18_ac8_approved_requirements_line_right_above_description() -> None:
    lines = _ao18(requirements_rev=2).turn.splitlines()
    at = lines.index("Ticket description:")
    assert lines[at - 1] == "The approved requirements (rev 2) are the source of truth where the description below says otherwise."  # TC-16
    assert lines[at + 1] == "owner/lead/dev"
    assert "source of truth" not in _ao18(resumed=True, requirements_rev=2).turn  # the description is only in a fresh session


def test_ao18_ac9_no_approved_requirements_no_line() -> None:
    assert "source of truth" not in _ao18(requirements_rev=None).turn  # TC-18, TC-19


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ao59_ac3_build_guides_point_to_test_related(template_name: str) -> None:
    build = _stage(template_name, "build")
    assert "call test_related, or run their test file, or -k), not the whole suite" in build
    assert OLD not in build.lower()


def test_ao59_ac3_build_guide_records_a_test_red_on_main() -> None:
    build = _stage("code", "build")
    assert "A test already red on main: write down its name and the main commit in the `handoff`" in build


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ao61_ac6_build_guides_say_the_office_runs_red_tests_again_on_main(template_name: str) -> None:
    build = _stage(template_name, "build")
    assert "the office runs the red tests again on main by itself (check repo:test and the merge gate)" in build


@pytest.mark.parametrize("template_name", ["code", "quick"])
def test_ao61_ac6_build_guides_say_no_worktree_to_prove_it(template_name: str) -> None:
    build = _stage(template_name, "build")
    assert "do not build a worktree (`git worktree add`) to prove it" in build


@pytest.mark.parametrize("template_name", ["code", "automation", "research", "doc"])
def test_ao59_ac3_close_guide_runs_no_tests(template_name: str) -> None:
    close = _stage(template_name, "close")
    assert "Do not run tests and do not change code" in close


def test_self2_ac9_understand_guide_warns_against_unmeasurable_words() -> None:
    understand = _stage("code", "understand")
    assert "Do not use words that cannot be measured in an AC" in understand
    assert "write a number, a limit or what the user sees" in understand and "put it in quotes" in understand
