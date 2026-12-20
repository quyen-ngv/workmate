"""AO-26: what the AI reads when it is woken because the CI of its pull request is red."""

from __future__ import annotations

from minions.domain.org import Actor
from minions.domain.run import WakeRequest, WakeSource
from minions.domain.stage import StageRun, default_templates
from minions.domain.work import Ticket
from minions.engine import prompt_pack

ERRORS = "- pytest: failed · 2 tests failed · https://ci.test/pytest\ntests/test_refund.py:42: AssertionError: 30 != 31"


def _turn(reason: dict[str, object]) -> str:
    template = default_templates()["code"]
    stage = template.stage("pr")
    assert stage is not None
    return prompt_pack.build(
        actor=Actor(id="copilot", position_id="ai-engineer", name="Minions"),
        ticket=Ticket(id=1, key="AO-26", title="t"),
        template=template,
        stage=stage,
        stage_run=StageRun(id=1, ticket_id=1, stage="pr", attempt=1, started_at=""),
        language="Vietnamese",
        team_name=None,
        project_line="",
        dossier="",
        guidelines=[],
        memories=[],
        skills=[],
        wake=WakeRequest(id=1, actor_id="copilot", source=WakeSource.COMMENT, payload={"reasons": [{"source": "comment", **reason}]}),
        resumed=True,
        answered=[],
        new_comments=[],
        changes=[],
        office_runs_tests=True,
    ).turn


def test_ac1_ci_wake_gives_the_ai_the_round_and_the_errors() -> None:
    turn = _turn({"ci": ERRORS, "commit": "a1b2c3d4e5f6a7b8", "round": 1, "limit": 2})

    assert f"The CI of the pull request is red on commit a1b2c3d4e5f6 (round 1/2). Failed checks:\n{ERRORS}" in turn


def test_ac6_extra_round_passes_on_the_persons_note() -> None:
    turn = _turn({"ci": ERRORS, "commit": "c3", "round": 3, "limit": 2, "note": "thử dữ liệu VIP"})

    assert "(round 3/2). A person's note: thử dữ liệu VIP Failed checks:" in turn


def test_ac1_ci_wake_without_detail_points_to_the_links() -> None:
    turn = _turn({"ci": "", "commit": "c1", "round": 1, "limit": 2})

    assert "(the code host gave no detail: open the links in the ticket's last comment)" in turn
