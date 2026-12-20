"""Tickets run in parallel, but two code stages that touch the same file never run at the same time."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.ids import utcnow
from mimions.domain.stage import StageDef, StageTemplate
from mimions.domain.work import ProjectAccess
from mimions.engine import overlap

from .fakes import FakeRuntime
from .seed import install_positions, seed_db

PLAN_A = "## File\n| src/mimions/services/codeintel.py | ensure |\n| tests/test_codeintel.py | test |"
PLAN_B = "Sửa `services/codeintel.py:132` và src/mimions/web/team_api.py"
PLAN_C = "Chỉ sửa src/mimions/web/static/team/team.js"


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, max_concurrent_runs=5), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    await o.scheduler.shutdown()
    await o.db.close()


def test_plan_paths_keep_relative_files_and_drop_line_numbers() -> None:
    assert overlap.plan_paths(PLAN_B) == {"services/codeintel.py", "src/mimions/web/team_api.py"}
    assert overlap.plan_paths("đọc ~/.mimions/index.db và https://x.io/a.py") == set()


def test_a_partial_path_matches_the_full_one() -> None:
    a = overlap.plan_paths(PLAN_A)
    assert overlap.shared(a, overlap.plan_paths(PLAN_B)) == ["src/mimions/services/codeintel.py"]
    assert overlap.shared(a, overlap.plan_paths(PLAN_C)) == []


def test_only_a_stage_with_code_checks_edits_code() -> None:
    tpl = StageTemplate(
        name="code",
        stages=[StageDef(id="understand"), StageDef(id="plan"), StageDef(id="build", checks=["repo:test"]), StageDef(id="pr")],
    )
    assert [s.id for s in tpl.stages if overlap.edits_code(tpl, s.id)] == ["build"]  # pr only writes the pr-description (AO-27)


async def _ticket(office: Office, actor_id: str, title: str, stage: str, plan: str, project_id: int | None) -> int:
    t = await office.tickets.create(title, assignee_actor_id=actor_id, project_id=project_id)
    await office.db.execute("UPDATE tickets SET stage = ?, stage_template = 'code' WHERE id = ?", (stage, t.id))
    await office.db.execute(
        "INSERT INTO documents(ticket_id, key, revision, body, updated_by, updated_at) VALUES (?, 'plan', 1, ?, 'x', ?)",
        (t.id, plan, utcnow()),
    )
    return t.id


async def test_builds_on_the_same_file_wait_others_run_in_parallel(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    pos = await office.org.find_position("writer")
    ai = await office.org.hire(pos.id, "Mimions")
    shop = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    a = await _ticket(office, ai.id, "A", "build", PLAN_A, shop.id)
    b = await _ticket(office, ai.id, "B", "build", PLAN_B, shop.id)  # same codeintel.py as A
    c = await _ticket(office, ai.id, "C", "build", PLAN_C, shop.id)  # another file
    d = await _ticket(office, ai.id, "D", "plan", PLAN_B, shop.id)  # planning only reads: never waits

    started = await office.scheduler.tick()
    assert len(started) == 3
    running = {int(s.split(":")[1]) for (_, s) in office.scheduler._busy}
    assert running == {a, c, d}
    key_a = (await office.tickets.get(a)).key
    assert office.scheduler.waiting[b] == (key_a, f"chờ {key_a} vì cùng sửa một đoạn code trong src/mimions/services/codeintel.py")
    status = await office.stages.status(b)
    assert status["status"] == "queued" and status["waiting_for"] == key_a and "cùng sửa" in status["status_label"]

    await office.scheduler.tick()  # the ticket says so once, however many ticks it waits
    notes = [c.body for c in await office.tickets.comments(b) if c.body.startswith("⏸")]
    assert len(notes) == 1 and key_a in notes[0] and "codeintel.py" in notes[0] and "tự chạy tiếp" in notes[0]


async def test_ac1_builds_on_the_same_file_in_two_projects_run_in_parallel(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    pos = await office.org.find_position("writer")
    ai = await office.org.hire(pos.id, "Mimions")
    shop = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    billing = await office.projects.create("Billing", path=None, access=ProjectAccess.READ_ONLY)
    await _ticket(office, ai.id, "A", "build", PLAN_A, shop.id)
    b = await _ticket(office, ai.id, "B", "build", PLAN_B, billing.id)  # same codeintel.py path, another repo

    started = await office.scheduler.tick()

    assert len(started) == 2
    assert b not in office.scheduler.waiting
    assert [c.body for c in await office.tickets.comments(b) if c.body.startswith("⏸")] == []


async def test_ac3_a_ticket_without_a_project_neither_waits_nor_holds_others(office: Office, runtime: FakeRuntime) -> None:
    runtime.hold = asyncio.Event()
    pos = await office.org.find_position("writer")
    ai = await office.org.hire(pos.id, "Mimions")
    shop = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    loose = await _ticket(office, ai.id, "A", "build", PLAN_A, None)
    b = await _ticket(office, ai.id, "B", "build", PLAN_B, shop.id)
    c = await _ticket(office, ai.id, "C", "build", PLAN_B, None)

    started = await office.scheduler.tick()

    assert len(started) == 3
    assert office.scheduler.waiting == {}
    assert {loose, b, c} == {int(s.split(":")[1]) for (_, s) in office.scheduler._busy}


def test_a_shared_test_file_holds_no_build() -> None:
    a = {"src/app/queue.py", "tests/test_stages.py", "web/Page.test.tsx"}
    b = {"src/app/checks.py", "tests/test_stages.py", "web/Page.test.tsx"}
    assert overlap.shared(a, b) == [], "each ticket has its own branch: tests in one file are a merge to settle, not a wait"
    assert overlap.shared({*a, "src/app/checks.py"}, b) == ["src/app/checks.py"]


def test_changed_paths_follow_the_projects_own_main_branch(tmp_path) -> None:
    import subprocess

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)

    git("init", "-q", "-b", "trunk")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("checkout", "-q", "-b", "t/work")
    (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "work")

    assert overlap.changed_paths(tmp_path, "trunk") == {"b.py"}
    assert overlap.changed_paths(tmp_path) == set()  # no branch called main here: the committed file is not seen


def test_one_file_waits_only_when_the_same_part_is_edited() -> None:
    a = overlap.plan_refs("sửa `src/app/team.js:120-140`")
    assert overlap.clashing(a, overlap.plan_refs("thêm nút ở src/app/team.js:900")) == []
    assert overlap.clashing(a, overlap.plan_refs("sửa src/app/team.js:150")) == ["src/app/team.js"]  # within MARGIN


def test_a_file_edited_at_unknown_lines_holds_a_build_only_when_it_is_short() -> None:
    a, b = overlap.plan_refs("sửa src/app/team.js"), overlap.plan_refs("sửa src/app/team.js:10")
    assert overlap.clashing(a, b, {"src/app/team.js": 5000}) == []
    assert overlap.clashing(a, b, {"src/app/team.js": 80}) == ["src/app/team.js"]
