"""AO-26: the pull request watcher reads the CI of the head commit at stage pr, wakes the AI for a red one at most twice in
a stage pr run, then a card asks a person. The code host is a fake adapter (tests/fake_adapters.py)."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import Conflict
from mimions.domain.work import Interaction, InteractionKind, Ticket
from mimions.ports.code import CiCheck
from mimions.ports.connection import ConnectionSpec, ConnectorError
from mimions.services.atlassian import ConnectedCodeHost
from mimions.web.server import create_app

from .fake_adapters import FakeCodeHost, connect, install, uninstall
from .fakes import FakeRuntime
from .seed import seed_db
from .test_web import HEADERS, TOKEN

PR_URL = "https://git.test/acme/billing/pull/7"
GHP_TOKEN = "ghp_" + "a1B2" * 9  # built at run time: no token-shaped literal in the source


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    install()
    await connect(o, "fake_code", write=True)
    yield o
    uninstall()
    await o.close()


async def ticket_at_pr(office: Office) -> Ticket:
    ai = await office.ensure_ai()
    ticket = await office.tickets.create("Hoàn tiền 30 ngày", description="x")
    await office.db.execute(
        "UPDATE tickets SET stage = 'pr', stage_template = 'code', pr_url = ?, assignee_actor_id = ?, status = 'in_review' WHERE id = ?",
        (PR_URL, ai.id, ticket.id),
    )
    ticket = await office.tickets.get(ticket.id)
    await office.stages.ensure_run(ticket)
    return ticket


def red(name: str = "pytest") -> CiCheck:
    return CiCheck(name=name, state="failed", description="2 tests failed", url=f"https://ci.test/{name}", ref="job:11")


def push_red(commit: str, *checks: CiCheck) -> None:
    FakeCodeHost.pr_head = commit
    FakeCodeHost.checks[commit] = list(checks) or [red()]


async def ci_reasons(office: Office, ticket: Ticket) -> list[dict[str, Any]]:
    rows = await office.db.fetchall("SELECT payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [r for row in rows for r in json.loads(row["payload_json"])["reasons"] if "ci" in r]


async def comments(office: Office, ticket: Ticket) -> list[str]:
    rows = await office.db.fetchall("SELECT body FROM comments WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [r["body"] for r in rows]


async def ci_cards(office: Office, ticket: Ticket) -> list[Interaction]:
    return [i for i in await office.interactions.pending(ticket_id=ticket.id) if i.kind == InteractionKind.CI_RED]


async def two_rounds_used(office: Office, ticket: Ticket) -> None:
    push_red("c1")
    await office.prs.poll()
    push_red("c2")
    await office.prs.poll()


# ---- AC-1 ---------------------------------------------------------------------------------------------------


async def test_ac1_red_check_on_the_head_commit_comments_and_wakes_the_ai_with_its_errors(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3d4e5f6", red("pytest"), CiCheck(name="ruff", state="passed"))
    FakeCodeHost.errors = {"pytest": "tests/test_refund.py:42: AssertionError: 30 != 31"}

    events = await office.prs.poll()

    reasons = await ci_reasons(office, ticket)
    assert events == [f"{ticket.key}: CI đỏ, vòng 1/2"]
    assert "🔴 CI đỏ trên commit a1b2c3d4e5 (vòng 1/2):\n- pytest: 2 tests failed (https://ci.test/pytest)" in await comments(office, ticket)
    assert reasons[0]["ci"] == "- pytest: failed · 2 tests failed · https://ci.test/pytest\ntests/test_refund.py:42: AssertionError: 30 != 31"


async def test_ac1_code_host_error_wakes_nobody_and_the_next_poll_reads_again(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")
    FakeCodeHost.ci_failure = ConnectorError("network", "Code host giả: hệ thống ngoài đang lỗi (500 GET /check-runs)")
    await office.prs.poll()
    FakeCodeHost.ci_failure = None

    await office.prs.poll()

    assert len(await ci_reasons(office, ticket)) == 1


async def test_ac1_code_host_error_leaves_no_comment(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")
    FakeCodeHost.ci_failure = ConnectorError("network", "Code host giả: hệ thống ngoài đang lỗi (500 GET /check-runs)")

    await office.prs.poll()

    assert not [c for c in await comments(office, ticket) if "CI" in c]


async def test_ac1_two_red_checks_are_both_named_when_the_errors_are_cut(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3", red("pytest"), red("mypy"), CiCheck(name="ruff", state="passed"))
    FakeCodeHost.errors = {"pytest": "E" * 9000, "mypy": "M" * 9000}

    await office.prs.poll()

    errors = (await ci_reasons(office, ticket))[0]["ci"]
    assert (len(errors) <= 8000, "- pytest:" in errors, "- mypy:" in errors, "ruff" in errors) == (True, True, True, False)


async def test_ac1_token_in_a_job_log_is_masked_everywhere(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")
    FakeCodeHost.errors = {"pytest": f"Error: push refused for token {GHP_TOKEN}"}

    await office.prs.poll()
    await office.prs.poll()

    run = await office.stages.current_run(ticket)
    kept = json.dumps(await ci_reasons(office, ticket)) + json.dumps(run.ci) + "".join(await comments(office, ticket))
    assert GHP_TOKEN not in kept


# ---- AC-4, AC-5 ---------------------------------------------------------------------------------------------


async def test_ac4_same_red_commit_polled_again_wakes_once(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")

    await office.prs.poll()
    await office.prs.poll()

    run = await office.stages.current_run(ticket)
    assert (len(await ci_reasons(office, ticket)), len(run.ci["rounds"])) == (1, 1)


async def test_ac4_second_poll_while_the_first_reads_the_host_wakes_once(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")
    FakeCodeHost.on_ci = office.prs.poll  # a webhook's poll runs while this one waits on the code host

    await office.prs.poll()

    ci_comments = [c for c in await comments(office, ticket) if c.startswith("🔴 CI đỏ")]
    assert (len(await ci_reasons(office, ticket)), len(ci_comments)) == (1, 1)


async def test_ac4_red_on_a_new_commit_is_round_two(office: Office) -> None:
    ticket = await ticket_at_pr(office)

    await two_rounds_used(office, ticket)

    assert [r["round"] for r in await ci_reasons(office, ticket)] == [1, 2]


async def test_ac5_third_red_commit_makes_a_card_instead_of_a_wake(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    await two_rounds_used(office, ticket)
    push_red("c3")

    events = await office.prs.poll()

    cards = await ci_cards(office, ticket)
    assert (events, len(await ci_reasons(office, ticket)), len(cards), cards[0].payload["commit"]) == ([f"{ticket.key}: CI đỏ, chờ người"], 2, 1, "c3")


async def test_ac5_ticket_with_a_ci_card_needs_a_person(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    await two_rounds_used(office, ticket)
    push_red("c3")

    await office.prs.poll()

    assert (await office.stages.status(ticket.id))["status"] == "needs_you"


async def test_ac5_fourth_red_commit_while_the_card_waits_makes_no_second_card(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    await two_rounds_used(office, ticket)
    push_red("c3")
    await office.prs.poll()
    push_red("c4")

    await office.prs.poll()

    assert len(await ci_cards(office, ticket)) == 1


# ---- AC-6, AC-7 ---------------------------------------------------------------------------------------------


async def card_after_two_rounds(office: Office, ticket: Ticket) -> Interaction:
    await two_rounds_used(office, ticket)
    push_red("c3")
    FakeCodeHost.errors = {"pytest": "tests/test_refund.py:42: AssertionError on c3"}
    await office.prs.poll()
    return (await ci_cards(office, ticket))[0]


async def test_ac6_one_more_round_wakes_the_ai_once_with_the_errors_of_that_commit(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)

    await office.answer(item.id, {"approved": True, "note": "thử lại với dữ liệu VIP"}, by="user")

    last = (await ci_reasons(office, ticket))[-1]
    assert (len(await ci_reasons(office, ticket)), last["commit"], "AssertionError on c3" in last["ci"], await ci_cards(office, ticket)) == (3, "c3", True, [])


async def test_ac6_card_of_an_old_stage_run_is_refused(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)
    await office.stages.reopen(ticket.id, "pr", reason="sửa lại PR", by="user")

    with pytest.raises(Conflict):
        await office.stages.answer_ci(item, {"approved": True}, by="user")


async def test_ac6_card_of_an_old_stage_run_wakes_nobody(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)
    await office.stages.reopen(ticket.id, "pr", reason="sửa lại PR", by="user")

    with pytest.raises(Conflict):
        await office.stages.answer_ci(item, {"approved": True}, by="user")

    assert len(await ci_reasons(office, ticket)) == 2


async def test_ac7_people_take_over_then_red_commits_wake_nobody_and_make_no_card(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)
    await office.answer(item.id, {"approved": False}, by="user")
    push_red("c4")

    await office.prs.poll()

    assert (len(await ci_reasons(office, ticket)), await ci_cards(office, ticket)) == (2, [])


async def test_ac7_taking_over_while_a_poll_reads_the_host_is_kept(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)

    async def take_over() -> None:
        await office.answer(item.id, {"approved": False}, by="user")

    FakeCodeHost.on_ci = take_over
    push_red("c4")
    await office.prs.poll()
    push_red("c5")
    await office.prs.poll()

    run = await office.stages.current_run(ticket)
    assert (run.ci.get("people"), len(await ci_reasons(office, ticket)), await ci_cards(office, ticket)) == (True, 2, [])


async def test_ac7_taking_over_does_not_carry_into_a_reopened_stage_pr(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    item = await card_after_two_rounds(office, ticket)
    await office.answer(item.id, {"approved": False}, by="user")
    await office.stages.reopen(ticket.id, "pr", reason="sửa lại PR", by="user")
    push_red("c5")

    await office.prs.poll()

    assert (await ci_reasons(office, ticket))[-1]["commit"] == "c5"


# ---- AC-8 ---------------------------------------------------------------------------------------------------


async def test_ac8_reopened_stage_pr_counts_from_round_one(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    await two_rounds_used(office, ticket)
    await office.stages.reopen(ticket.id, "pr", reason="sửa lại PR", by="user")
    push_red("c3")

    await office.prs.poll()

    assert [r["round"] for r in await ci_reasons(office, ticket)] == [1, 2, 1]


async def test_ac8_reopened_stage_pr_asks_a_person_again_after_two_more_rounds(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    await two_rounds_used(office, ticket)
    await office.stages.reopen(ticket.id, "pr", reason="sửa lại PR", by="user")
    for commit in ("d1", "d2", "d3"):
        push_red(commit)
        await office.prs.poll()

    assert (len(await ci_reasons(office, ticket)), [c.payload["commit"] for c in await ci_cards(office, ticket)]) == (4, ["d3"])


# ---- AC-9 ---------------------------------------------------------------------------------------------------


async def test_ac9_commit_without_checks_is_no_ci_and_wakes_nobody(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    FakeCodeHost.pr_head = "a1b2c3"

    await office.prs.poll()

    run = await office.stages.current_run(ticket)
    assert (run.ci["status"], await ci_reasons(office, ticket)) == ("none", [])


async def test_ac9_host_without_ci_reading_is_no_ci(office: Office) -> None:
    host = ConnectedCodeHost(ConnectionSpec(id="other", use="other"), object())

    assert await host.ci("acme/billing", "a1b2c3") == []


# ---- AC-10 --------------------------------------------------------------------------------------------------


HOOK_SECRET = "hook-secret-0123456789"


async def deliver_check_run(office: Office, signed_with: str = HOOK_SECRET) -> dict[str, Any] | None:
    spec = ConnectionSpec(id="gh", use="github", config={"org": "acme"})
    await office.connections.save(spec, secret={"token": "ghp_x", "webhook_secret": HOOK_SECRET})
    body = json.dumps({"action": "completed", "check_run": {"head_sha": "a1b2c3"}, "repository": {"full_name": "acme/billing"}}).encode()
    sign = "sha256=" + hmac.new(signed_with.encode(), body, hashlib.sha256).hexdigest()
    received = await office.webhooks.receive("gh", {"X-GitHub-Event": "check_run", "X-Hub-Signature-256": sign}, body)
    await office.webhooks.wait()
    return received


async def test_ac10_check_run_delivery_reads_the_pull_request_now(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")

    received = await deliver_check_run(office)

    row = await office.db.fetchone("SELECT kind, result FROM webhook_events WHERE id = ?", (received["id"],))
    assert (row["kind"], row["result"]) == ("ci", f"{ticket.key}: CI đỏ, vòng 1/2")


async def test_ac10_check_run_with_a_wrong_signature_reads_no_pull_request(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3")

    received = await deliver_check_run(office, signed_with=HOOK_SECRET.upper())  # another key than the connection's

    assert (received, await ci_reasons(office, ticket)) == (None, [])


# ---- AC-11 --------------------------------------------------------------------------------------------------


async def stage_view(office: Office, ticket: Ticket) -> dict[str, Any]:
    transport = httpx.ASGITransport(app=create_app(office, TOKEN))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8765") as client:
        await client.get(f"/login?t={TOKEN}", follow_redirects=False)
        response = await client.get(f"/api/tickets/{ticket.key}/stage", headers=HEADERS)
    return response.json()


async def test_ac11_stage_view_shows_red_ci_its_checks_and_rounds(office: Office) -> None:
    ticket = await ticket_at_pr(office)
    push_red("a1b2c3", red("pytest"), red("mypy"))
    await office.prs.poll()

    data = await stage_view(office, ticket)

    assert data["ci"] == {"status": "red", "commit": "a1b2c3", "failed": ["pytest", "mypy"], "rounds": 1, "limit": 2, "waiting": False, "people": False}


async def test_ac11_stage_view_before_any_look_is_no_ci(office: Office) -> None:
    ticket = await ticket_at_pr(office)

    data = await stage_view(office, ticket)

    assert (data["ci"]["status"], data["ci"]["rounds"]) == ("none", 0)
