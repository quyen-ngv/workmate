"""AO-47 through the web API: a ticket's priority (AC-9) and the waiting times of Số đo (AC-4)."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

from .test_web import HEADERS, login
from .test_web_team import office_client  # noqa: F401  (fixture re-export)


def _ticket_priority(office, c, key: str) -> str:
    async def read() -> str:
        return (await office.tickets.get(key)).priority.value

    return c.portal.call(read)


async def _wait_row(office, key: str, reason: str, started_hours_ago: float, ended_hours_ago: float) -> None:
    ticket = await office.tickets.get(key)
    now = datetime.now(UTC)
    await office.db.execute(
        "INSERT INTO ticket_waits(ticket_id, reason, started_at, ended_at) VALUES (?, ?, ?, ?)",
        (ticket.id, reason, (now - timedelta(hours=started_hours_ago)).isoformat(timespec="seconds"), (now - timedelta(hours=ended_hours_ago)).isoformat(timespec="seconds")),
    )


def test_ac9_task_given_with_priority_high_is_saved_high(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)

    task = c.post("/api/tasks", json={"title": "Sửa main đỏ", "template": "code", "priority": "high"}, headers=HEADERS).json()

    assert task["priority"] == "high"
    assert _ticket_priority(office, c, task["key"]) == "high"


def test_ac9_task_given_without_priority_is_medium(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)

    task = c.post("/api/tasks", json={"title": "Thêm báo cáo tuần", "template": "code"}, headers=HEADERS).json()

    assert _ticket_priority(office, c, task["key"]) == "medium"


def test_ac9_priority_changed_to_critical_on_the_ticket_is_saved_and_shown(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    task = c.post("/api/tasks", json={"title": "Sửa main đỏ", "template": "code"}, headers=HEADERS).json()

    changed = c.post(f"/api/tickets/{task['key']}/priority", json={"priority": "critical"}, headers=HEADERS)

    assert changed.status_code == 200 and changed.json()["priority"] == "critical"
    assert c.get(f"/api/tickets/{task['key']}", headers=HEADERS).json()["ticket"]["priority"] == "critical"


def test_ac9_unknown_priority_is_refused_and_nothing_changes(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    task = c.post("/api/tasks", json={"title": "Sửa main đỏ", "template": "code", "priority": "high"}, headers=HEADERS).json()

    refused = c.post(f"/api/tickets/{task['key']}/priority", json={"priority": "urgent"}, headers=HEADERS)

    assert refused.status_code == 422
    assert _ticket_priority(office, c, task["key"]) == "high"


def test_ac4_metrics_give_the_waiting_hours_of_each_reason_for_the_days_chosen(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    task = c.post("/api/tasks", json={"title": "Hoàn tiền", "template": "code"}, headers=HEADERS).json()
    c.portal.call(_wait_row, office, task["key"], "capacity", 5, 3)
    c.portal.call(_wait_row, office, task["key"], "overlap", 2, 1)

    numbers = c.get("/api/metrics?days=7", headers=HEADERS).json()["waits"]

    assert {r["reason"]: r["seconds"] for r in numbers["reasons"] if r["count"]} == {"capacity": 7200, "overlap": 3600}
    assert [(t["key"], t["seconds"]) for t in numbers["tickets"]] == [(task["key"], 10800)]


def test_ao79_ac3_board_gives_the_quota_hold_while_the_office_holds_new_runs(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)
    resets_at = int(time.time() + 3300)
    office.scheduler.observe_rate_limit({"status": "allowed_warning", "kind": "five_hour", "utilization": 0.94, "resets_at": resets_at})

    board = c.get("/api/board", headers=HEADERS).json()

    assert board["quota_hold"] == {"until": float(resets_at), "utilization": 0.94, "kind": "five_hour"}


def test_ao79_ac3_board_gives_no_quota_hold_when_nothing_is_held(office_client) -> None:  # noqa: F811
    office, c = office_client
    login(c)

    board = c.get("/api/board", headers=HEADERS).json()

    assert board["quota_hold"] is None
