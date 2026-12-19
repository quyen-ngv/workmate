"""AO-19 (done on the machine, 19/12): the activity says what is happening while the office runs its slow checks,
and the page shows a ticking "now" line while a run is going."""

from __future__ import annotations

from pathlib import Path

import pytest

from mimions.app import Office
from mimions.engine.activity import ActivityTracker
from mimions.services.checks import CheckResult

from .test_tests_catch_change import office, run_check, setup  # noqa: F401  (fixture)

JS = Path(__file__).resolve().parents[1] / "src/mimions/web/static/team/team.js"


def test_check_start_is_a_running_line_the_result_replaces() -> None:
    tracker = ActivityTracker()
    start = tracker.classify("r", "check_start", {"id": "repo:test", "n": 10, "of": 13, "call_id": "check:repo:test:1"})
    assert start is not None and start.status == "running" and start.call_id == "check:repo:test:1"
    assert "repo:test (10/13)" in start.title and "toàn bộ test" in start.title
    mutant = tracker.classify("r", "check_start", {"id": "tests_catch_change", "n": 13, "of": 13, "call_id": "c2"})
    assert mutant is not None and "bản main" in mutant.title
    done = tracker.classify("r", "check", {**CheckResult(id="repo:test", status="passed", summary="ok").model_dump(), "call_id": "check:repo:test:1"})
    assert done is not None and done.call_id == "check:repo:test:1" and done.status == "ok"


async def test_runner_says_before_a_slow_check_and_not_before_a_quick_one(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket_id, repo = await setup(office, tmp_path, code="def total(x):\n    return x * 2\n", test="assert True\n")
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage("build")
    srun = await office.stages.ensure_run(ticket)
    seen: list[tuple[str, dict]] = []

    async def event(_run_id: str, kind: str, payload: dict) -> None:
        seen.append((kind, payload))

    monkeypatch.setattr(office.runs, "event", event)
    await office.stages.checks.run(ticket, stage, srun, workspace=repo, run_id="run_x", only=["outputs", "repo:test"])
    kinds = [(k, p.get("id")) for k, p in seen]
    assert kinds == [("check", "outputs"), ("check_start", "repo:test"), ("check", "repo:test")]
    start, result = seen[1][1], seen[2][1]
    assert start["n"] == 2 and start["of"] == 2 and start["call_id"] == result["call_id"]
    assert "call_id" not in seen[0][1]


def test_page_has_a_ticking_now_line() -> None:
    js = JS.read_text(encoding="utf-8")
    assert "function nowLine(" in js and "setInterval(tickNow, 1000)" in js
    assert "nowLine(key)" in js  # rendered at the end of the activity
