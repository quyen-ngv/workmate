"""AO-39: a red CI check on a project's main branch, delivered by a code host webhook, becomes a quick ticket; the same
check red again comments on it; passing on a re-run marks it flaky. The code host is the fake adapter
(tests/fake_adapters.py): its webhook takes the event as JSON, the payload of each real host is read in test_ci_adapters."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.work import Project, ProjectAccess, Ticket

from .fake_adapters import FakeCodeHost, connect, install, uninstall
from .fakes import FakeRuntime
from .seed import seed_db
from .test_docweb import web  # noqa: F401  (fixture)
from .test_web import HEADERS

REPO = "acme/shop"
CHECK = "CI / test"
LOG_URL = "https://ci.test/acme/shop/runs/11"
GHP_TOKEN = "ghp_" + "e5F6" * 9  # built at run time: no token-shaped literal in the source


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    install()
    await connect(o, "fake_code")
    yield o
    uninstall()
    await o.close()


async def shop(office: Office, *, ci_tickets: bool = True, main_branch: str = "main") -> Project:
    project = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    return await office.projects.configure(project.id, repo_url=f"https://git.test/{REPO}", main_branch=main_branch, ci_tickets=ci_tickets)


async def deliver(office: Office, state: str, commit: str, *, ref: str = "main", check: str = CHECK, check_key: str = "") -> None:
    event = {
        "kind": "ci", "repo": REPO, "ref": ref, "commit": commit, "check_key": check_key,
        "check": {"name": check, "state": state, "description": "2 tests failed", "url": LOG_URL},
    }  # fmt: skip
    await office.webhooks.receive("fake-code", {"X-Fake-Signature": "ok"}, json.dumps(event).encode())
    await office.webhooks.wait()


async def tickets_of(office: Office, project: Project) -> list[Ticket]:
    rows = await office.db.fetchall("SELECT id FROM tickets WHERE project_id = ? ORDER BY id", (project.id,))
    return [await office.tickets.get(row["id"]) for row in rows]


async def ci_comments(office: Office, ticket: Ticket) -> list[str]:
    rows = await office.db.fetchall("SELECT body FROM comments WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [row["body"] for row in rows if "lần thứ" in row["body"] or "flaky" in row["body"]]


# ---- AC-1, AC-2 -----------------------------------------------------------------------------------------------


async def test_ao39_ac1_red_check_on_main_creates_one_started_quick_ticket(office: Office) -> None:
    project = await shop(office)
    FakeCodeHost.errors = {CHECK: "FAILED tests/test_cart.py::test_total - assert 3 == 4"}

    await deliver(office, "failed", "c1a2b3c4d5")

    (ticket,) = await tickets_of(office, project)
    assert (ticket.title, ticket.stage_template, ticket.stage is not None) == ("CI đỏ: CI / test (acme/shop)", "quick", True)


async def test_ao39_ac1_ticket_description_has_repo_branch_commit_link_and_filtered_log(office: Office) -> None:
    project = await shop(office)
    FakeCodeHost.errors = {CHECK: "FAILED tests/test_cart.py::test_total - assert 3 == 4"}

    await deliver(office, "failed", "c1a2b3c4d5")

    (ticket,) = await tickets_of(office, project)
    found = [part in ticket.description for part in (REPO, "main", "c1a2b3c4d5", LOG_URL, "FAILED tests/test_cart.py::test_total - assert 3 == 4")]
    assert found == [True, True, True, True, True]


async def test_ao39_ac2_build_without_log_puts_name_description_and_link_in_the_ticket(office: Office) -> None:
    project = await shop(office)

    await deliver(office, "failed", "c1a2b3c4d5", check="Jenkins #88")

    (ticket,) = await tickets_of(office, project)
    found = [part in ticket.description for part in ("Jenkins #88", "2 tests failed", LOG_URL)]
    assert found == [True, True, True]


async def test_ao39_ac2_build_in_progress_creates_nothing(office: Office) -> None:
    project = await shop(office)

    await deliver(office, "running", "c1a2b3c4d5")

    assert await tickets_of(office, project) == []


# ---- AC-3, AC-4 -----------------------------------------------------------------------------------------------


async def test_ao39_ac3_same_check_red_on_another_commit_comments_on_the_open_ticket(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")

    await deliver(office, "failed", "c2d3e4f5a6")

    (ticket,) = await tickets_of(office, project)
    (comment,) = await ci_comments(office, ticket)
    assert ["lần thứ 2" in comment, "c2d3e4f5a6" in comment, LOG_URL in comment] == [True, True, True]


async def test_ao39_ac3_build_with_a_new_number_and_the_same_key_comments_on_the_open_ticket(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5", check="shop-ci #88", check_key="shop-ci")

    await deliver(office, "failed", "c2d3e4f5a6", check="shop-ci #89", check_key="shop-ci")

    (ticket,) = await tickets_of(office, project)
    assert len(await ci_comments(office, ticket)) == 1


async def test_ao39_ac5_rerun_with_a_new_build_number_and_the_same_key_marks_flaky(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5", check="shop-ci #88", check_key="shop-ci")

    await deliver(office, "passed", "c1a2b3c4d5", check="shop-ci #90", check_key="shop-ci")

    (ticket,) = await tickets_of(office, project)
    assert ticket.title.startswith("CI flaky:")


async def test_ao39_ac4_ticket_done_then_red_again_creates_a_new_ticket(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")
    (first,) = await tickets_of(office, project)
    await office.db.execute("UPDATE tickets SET status = 'done' WHERE id = ?", (first.id,))

    await deliver(office, "failed", "c2d3e4f5a6")

    assert [t.title for t in await tickets_of(office, project)] == ["CI đỏ: CI / test (acme/shop)", "CI đỏ: CI / test (acme/shop)"]


@pytest.mark.parametrize(("status", "tickets", "comments"), [("cancelled", 2, 0), ("in_review", 1, 1)])
async def test_ao39_ac4_status_of_the_earlier_ticket_decides(office: Office, status: str, tickets: int, comments: int) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")
    (first,) = await tickets_of(office, project)
    await office.db.execute("UPDATE tickets SET status = ? WHERE id = ?", (status, first.id))

    await deliver(office, "failed", "c2d3e4f5a6")

    assert (len(await tickets_of(office, project)), len(await ci_comments(office, first))) == (tickets, comments)


# ---- AC-5, AC-6 -----------------------------------------------------------------------------------------------


async def test_ao39_ac5_pass_on_the_red_commit_marks_the_ticket_flaky(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")

    await deliver(office, "passed", "c1a2b3c4d5")

    (ticket,) = await tickets_of(office, project)
    (comment,) = await ci_comments(office, ticket)
    assert (ticket.title, "flaky: qua khi chạy lại" in comment) == ("CI flaky: CI / test (acme/shop)", True)


async def test_ao39_ac6_two_deliveries_of_one_red_result_at_once_make_one_ticket(office: Office) -> None:
    project = await shop(office)
    event = {"kind": "ci", "repo": REPO, "ref": "main", "commit": "c1a2b3c4d5", "check": {"name": CHECK, "state": "failed", "url": LOG_URL}}
    body = json.dumps(event).encode()

    await asyncio.gather(*(office.webhooks.receive("fake-code", {"X-Fake-Signature": "ok"}, body) for _ in range(2)))
    await office.webhooks.wait()

    (ticket,) = await tickets_of(office, project)
    assert await ci_comments(office, ticket) == []


# ---- AC-7, AC-8 -----------------------------------------------------------------------------------------------


async def test_ao39_ac7_project_with_the_switch_off_by_default_gets_no_ticket(office: Office) -> None:
    project = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    project = await office.projects.configure(project.id, repo_url=f"https://git.test/{REPO}")

    await deliver(office, "failed", "c1a2b3c4d5")

    assert await tickets_of(office, project) == []


async def test_ao39_ac7_switch_turned_off_adds_no_comment(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")
    await office.projects.configure(project.id, ci_tickets=False)

    await deliver(office, "failed", "c2d3e4f5a6")

    (ticket,) = await tickets_of(office, project)
    assert await ci_comments(office, ticket) == []


async def test_ao39_ac8_red_check_on_another_branch_creates_nothing(office: Office) -> None:
    project = await shop(office)

    await deliver(office, "failed", "c1a2b3c4d5", ref="feature/x")

    assert await tickets_of(office, project) == []


@pytest.mark.parametrize(("main_head", "tickets"), [("c1a2b3c4d5", 1), ("c9e8d7c6b5", 0)])
async def test_ao39_ac8_event_without_branch_counts_when_the_commit_is_the_head_of_main(office: Office, main_head: str, tickets: int) -> None:
    project = await shop(office)
    FakeCodeHost.branch_heads = {"main": main_head}

    await deliver(office, "failed", "c1a2b3c4d5", ref="")

    assert len(await tickets_of(office, project)) == tickets


@pytest.mark.parametrize(("ref", "tickets"), [("develop", 1), ("main", 0)])
async def test_ao39_ac8_main_branch_of_the_project_is_the_one_watched(office: Office, ref: str, tickets: int) -> None:
    project = await shop(office, main_branch="develop")

    await deliver(office, "failed", "c1a2b3c4d5", ref=ref)

    assert len(await tickets_of(office, project)) == tickets


# ---- AC-11 ----------------------------------------------------------------------------------------------------


async def test_ao39_ac11_token_in_the_log_is_masked_in_the_ticket(office: Office) -> None:
    project = await shop(office)
    FakeCodeHost.errors = {CHECK: f"Error: push refused for token {GHP_TOKEN}"}

    await deliver(office, "failed", "c1a2b3c4d5")

    (ticket,) = await tickets_of(office, project)
    assert GHP_TOKEN not in ticket.description


async def test_ao39_ac11_token_in_the_log_is_masked_in_the_comment(office: Office) -> None:
    project = await shop(office)
    await deliver(office, "failed", "c1a2b3c4d5")
    FakeCodeHost.errors = {CHECK: f"Error: push refused for token {GHP_TOKEN}"}

    await deliver(office, "failed", "c2d3e4f5a6")

    (ticket,) = await tickets_of(office, project)
    (comment,) = await ci_comments(office, ticket)
    assert GHP_TOKEN not in comment


# ---- AC-9: the switch through the API ---------------------------------------------------------------------------


def project_view(c, project_id: str) -> dict:
    return next(p for p in c.get("/api/setup").json()["projects"] if p["id"] == project_id)


def test_ao39_ac9_new_project_has_the_switch_off(web) -> None:  # noqa: F811
    _office, c, _team, _people, project = web

    assert project_view(c, project.id)["ci_tickets"] is False


@pytest.mark.parametrize("value", [True, False])
def test_ao39_ac9_switch_set_through_the_api_is_read_back(web, value: bool) -> None:  # noqa: F811
    _office, c, _team, _people, project = web
    body = {"id": project.id, "name": project.name, "path": project.path, "ci_tickets": not value}
    c.post("/api/setup/project", json=body, headers=HEADERS)

    answer = c.post("/api/setup/project", json={**body, "ci_tickets": value}, headers=HEADERS)

    assert (answer.status_code, project_view(c, project.id)["ci_tickets"]) == (200, value)


def test_ao39_ac9_save_without_the_switch_keeps_it(web) -> None:  # noqa: F811
    _office, c, _team, _people, project = web
    body = {"id": project.id, "name": project.name, "path": project.path}
    c.post("/api/setup/project", json={**body, "ci_tickets": True}, headers=HEADERS)

    c.post("/api/setup/project", json=body, headers=HEADERS)

    assert project_view(c, project.id)["ci_tickets"] is True
