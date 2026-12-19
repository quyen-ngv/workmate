"""AO-19: the line of a check the office is running says how long its last real run took (BR-2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.domain.work import ProjectAccess
from mimions.engine.activity import ActivityTracker, duration_text

from .test_quality import build_ticket
from .test_tests_catch_change import DOUBLE, GOOD, office, setup  # noqa: F401  (fixture)


async def record(office: Office, ticket_id: int, data: dict) -> None:  # noqa: F811
    """A finished stage run of the ticket whose repo:test result carries `data`."""
    srun = await office.stages.ensure_run(await office.tickets.get(ticket_id))
    result = {"id": "repo:test", "status": "passed", "summary": "1 lệnh chạy thành công", "data": data}
    await office.db.execute("UPDATE stage_runs SET checks_json = ? WHERE id = ?", (json.dumps([result]), srun.id))


async def run_repo_test(office: Office, ticket_id: int, repo: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, list]:  # noqa: F811
    """Run repo:test of the build stage; (the title of its "running" line, the results)."""
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage("build")
    srun = await office.stages.ensure_run(ticket)
    starts: list[dict] = []

    async def event(_run_id: str, kind: str, payload: dict) -> None:
        if kind == "check_start":
            starts.append(payload)

    monkeypatch.setattr(office.runs, "event", event)
    results = await office.stages.checks.run(ticket, stage, srun, workspace=repo, run_id="run_x", only=["repo:test"])
    line = ActivityTracker().classify("run_x", "check_start", starts[0])
    assert line is not None
    return line.title, results


async def other_ticket(office: Office, ticket_id: int) -> int:  # noqa: F811
    project = await office.projects.get((await office.tickets.get(ticket_id)).project_id)
    return await build_ticket(office, project)


async def test_ac6_running_line_shows_the_ticket_s_last_run(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    await record(office, ticket, {"seconds": 125})

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert "Office đang chạy check repo:test (1/1, lần trước ~2 phút)" in title


@pytest.mark.parametrize(("seconds", "text"), [(0.4, "~0 giây"), (59, "~59 giây"), (59.6, "~1 phút"), (60, "~1 phút"), (3000, "~50 phút")])
def test_ac6_duration_reads_in_seconds_under_a_minute_and_in_minutes_from_one(seconds: float, text: str) -> None:
    assert duration_text(seconds) == text


async def test_ac6_a_real_run_records_its_seconds_and_a_kept_result_does_not(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)

    _, first = await run_repo_test(office, ticket, repo, monkeypatch)
    _, again = await run_repo_test(office, ticket, repo, monkeypatch)

    assert isinstance(first[0].data["seconds"], float)
    assert "giữ kết quả lần trước" in again[0].summary
    assert "seconds" not in again[0].data


async def test_ac6_only_kept_results_give_no_estimate(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    await record(office, ticket, {"head": "abc"})

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert "lần trước" not in title


async def test_ac7_without_a_run_of_its_own_the_line_shows_another_ticket_of_the_project(
    office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    await record(office, await other_ticket(office, ticket), {"seconds": 300})

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert "lần trước ~5 phút" in title


async def test_ac7_the_ticket_s_own_run_wins_over_another_ticket(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    await record(office, ticket, {"seconds": 40})
    await record(office, await other_ticket(office, ticket), {"seconds": 300})

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert "lần trước ~40 giây" in title


async def test_ac8_no_run_in_the_project_gives_no_estimate(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert title.startswith("Office đang chạy check repo:test (1/1)")


async def test_ac8_a_run_in_another_project_gives_no_estimate(office: Office, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ticket, repo = await setup(office, tmp_path, code=DOUBLE, test=GOOD)
    (tmp_path / "other").mkdir()
    elsewhere = await office.projects.create("khác", path=str(tmp_path / "other"), access=ProjectAccess.WORKTREE)
    stranger = await build_ticket(office, elsewhere)
    await record(office, stranger, {"seconds": 300})

    title, _ = await run_repo_test(office, ticket, repo, monkeypatch)

    assert "lần trước" not in title
