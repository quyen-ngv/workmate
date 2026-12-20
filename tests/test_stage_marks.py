"""AO-19: the stepper of a ticket forced to done shows no current stage and the stages it skipped (seen on AO-9)."""

from __future__ import annotations

from minions.domain.stage import StageOutcome, StageRun, stage_marks
from minions.domain.work import Ticket, TicketStatus

from .test_waive import HEADERS, web  # noqa: F401  (fixture)

CODE = ["understand", "plan", "build", "pr", "close"]


def ticket_at(stage: str, status: TicketStatus) -> Ticket:
    return Ticket(id=9, key="AO-9", title="Tổng tiền", status=status, created_by="user", created_at="2026-12-19T10:00:00Z", updated_at="2026-12-19T10:00:00Z", stage=stage)


def run(run_id: int, stage: str, outcome: str | None) -> StageRun:
    return StageRun(id=run_id, ticket_id=9, stage=stage, attempt=1, started_at="2026-12-19T10:00:00Z", outcome=outcome)


def test_ac9_ticket_forced_done_at_build_has_no_current_stage_and_skips_the_rest() -> None:
    runs = [
        run(1, "understand", StageOutcome.COMPLETED.value),
        run(2, "plan", StageOutcome.COMPLETED.value),
        run(3, "build", StageOutcome.SKIPPED.value),
        run(4, "pr", StageOutcome.SKIPPED.value),
        run(5, "close", StageOutcome.SKIPPED.value),
    ]

    marks = stage_marks(CODE, ticket_at("build", TicketStatus.DONE), runs)

    assert marks == {"understand": "past", "plan": "past", "build": "skipped", "pr": "skipped", "close": "skipped"}


def test_ac9_ticket_working_at_build_shows_build_as_current() -> None:
    runs = [run(1, "understand", "completed"), run(2, "plan", "completed"), run(3, "build", None)]

    marks = stage_marks(CODE, ticket_at("build", TicketStatus.IN_PROGRESS), runs)

    assert marks == {"understand": "past", "plan": "past", "build": "cur", "pr": "", "close": ""}


def test_ac9_ticket_done_through_close_shows_every_stage_past() -> None:
    runs = [run(i, stage, "completed") for i, stage in enumerate(CODE, 1)]

    marks = stage_marks(CODE, ticket_at("close", TicketStatus.DONE), runs)

    assert marks == dict.fromkeys(CODE, "past")


def test_ac9_ticket_reopened_after_a_forced_done_does_not_show_later_stages_skipped() -> None:
    runs = [run(1, "build", "skipped"), run(2, "pr", "skipped"), run(3, "close", "skipped"), run(4, "build", None)]

    marks = stage_marks(CODE, ticket_at("build", TicketStatus.IN_PROGRESS), runs)

    assert (marks["build"], marks["pr"], marks["close"]) == ("cur", "", "")


def test_ac9_stage_api_returns_the_marks_of_a_ticket_forced_done(web) -> None:  # noqa: F811
    office, c = web

    async def at_build() -> str:
        ticket = await office.tickets.create("Hoàn tiền", description="x")
        await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))
        await office.stages._open_run(ticket.id, "build")
        return ticket.key

    key = c.portal.call(at_build)
    forced = c.post(f"/api/tickets/{key}/control", json={"cmd": "force", "status": "done", "text": "đã merge tay"}, headers=HEADERS)
    assert forced.status_code == 200, forced.text

    marks = c.get(f"/api/tickets/{key}/stage").json()["marks"]

    assert marks == {"understand": "past", "plan": "past", "build": "skipped", "pr": "skipped", "close": "skipped"}
