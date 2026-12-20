"""Watches the pull requests of tickets waiting at the merge gate: a merged PR moves the ticket on; new review
comments wake the AI (it reads them with pr_comments, fixes and replies); a red CI on a new head commit wakes it with
the errors, at most ci.MAX_ROUNDS times in one stage pr run, then a card asks a person (AO-26). Polling, so no public
webhook is needed."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import TYPE_CHECKING, Any

from mimions.domain import ci
from mimions.domain.errors import OfficeError
from mimions.domain.ids import utcnow
from mimions.domain.run import WakeSource
from mimions.domain.work import InteractionKind, Ticket

from .atlassian import pr_host
from .check_errors import render_ci

if TYPE_CHECKING:
    from mimions.app import Office
    from mimions.domain.stage import StageRun

    from .atlassian import ConnectedCodeHost

log = logging.getLogger(__name__)


class PullRequestWatcher:
    def __init__(self, office: Office, interval_s: float = 120) -> None:
        self.office = office
        self.interval_s = interval_s
        self.seen: dict[int, set[int]] = {}  # ticket id → review comment ids already passed on

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            with contextlib.suppress(Exception):
                await self.poll()

    async def poll(self) -> list[str]:
        """One pass. Returns what happened, e.g. ["AO-3 merged", "AO-4: 2 new comments", "AO-5: CI đỏ, vòng 1/2"]."""
        office = self.office
        events: list[str] = []
        rows = await office.db.fetchall("SELECT id FROM tickets WHERE stage = 'pr' AND pr_url IS NOT NULL AND status NOT IN ('done', 'cancelled')")
        for row in rows:
            ticket = await office.tickets.get(row["id"])
            # the nearest code-host connection that owns the URL (Bitbucket, GitHub…)
            found = await pr_host(office, office.sourcehub.scope(ticket), ticket.pr_url or "")
            if found is None:
                continue
            host, repo, number = found
            try:
                info = await host.pr_get(repo, number)
                comments = await host.pr_comments(repo, number)
            except OfficeError as exc:
                log.warning("pull request %s: %s", ticket.pr_url, exc)
                continue
            if info.get("state") == "MERGED":
                await office.stages.external_passed(ticket.id, "merge", by=host.label, note=f"PR #{number} đã merge")
                events.append(f"{ticket.key} merged")
                continue
            said = await self._comments(ticket, host.label, number, comments)
            if said:
                events.append(said)
            try:
                seen = await self._ci(ticket, host, repo, str(info.get("head") or ""))
            except OfficeError as exc:  # the next pass asks again
                log.warning("CI of pull request %s: %s", ticket.pr_url, exc)
                continue
            if seen:
                events.append(seen)
        return events

    async def _comments(self, ticket: Ticket, who: str, number: int, comments: list[dict[str, Any]]) -> str | None:
        """New review comments: a ticket comment listing them and a wake for the AI."""
        office = self.office
        seen = self.seen.setdefault(ticket.id, await self._known(ticket.id))
        fresh = [c for c in comments if c["id"] not in seen and c.get("by") and not c.get("resolved")]
        if not fresh:
            return None
        seen.update(c["id"] for c in fresh)
        lines = "\n".join(f"- #{c['id']} {c['by']}" + (f" {c['file']}:{c['line']}" if c.get("file") else "") + f": {c['text'][:300]}" for c in fresh)
        await office.tickets.add_comment(ticket.id, f"💬 Review mới trên PR #{number} ({len(fresh)}):\n{lines}", author_kind="review", author_id=who)
        await office.db.execute(
            "INSERT INTO work_products(ticket_id, kind, ref, metadata_json, created_at) VALUES (?, 'review_seen', ?, '{}', datetime('now'))",
            (ticket.id, ",".join(str(c["id"]) for c in fresh)),
        )
        if ticket.assignee_actor_id:
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.COMMENT, ticket_id=ticket.id, payload={"review": len(fresh)})
            office.scheduler.kick()
        return f"{ticket.key}: {len(fresh)} new comments"

    async def _known(self, ticket_id: int) -> set[int]:
        rows = await self.office.db.fetchall("SELECT ref FROM work_products WHERE ticket_id = ? AND kind = 'review_seen'", (ticket_id,))
        return {int(x) for r in rows for x in str(r["ref"]).split(",") if x.strip().isdigit()}

    # ---- CI (AO-26)

    async def _ci(self, ticket: Ticket, host: ConnectedCodeHost, repo: str, head: str) -> str | None:
        """Read the CI of the head commit, keep it on the stage pr run, and wake the AI or ask a person when domain/ci says so."""
        office = self.office
        srun = await office.stages.current_run(ticket)
        if srun is None or srun.stage != "pr":
            return None
        row = await office.db.fetchone("SELECT ci_json FROM stage_runs WHERE id = ?", (srun.id,))
        before = row["ci_json"] if row else "{}"
        seen = json.loads(before or "{}")
        checks = await host.ci(repo, head)
        status = ci.summarize([c["state"] for c in checks])
        red = [c for c in checks if c["state"] == "failed"]
        step = ci.next_step(seen, head, status)
        errors = ""
        if step != ci.NOTHING:
            for check in red:
                # logs are the host's text: secrets are masked before anything is kept or sent (R-5)
                check["errors"] = office.redact(await host.ci_errors(repo, check))
                check["description"] = office.redact(check.get("description") or "")
            errors = render_ci(red)
        state = ci.record(seen, head, status, [c["name"] for c in red], step, at=utcnow())
        if state != seen:
            # written only over the state this pass read: another poll (a webhook) or a person's answer that came in
            # while the code host was asked wins, and this pass neither wakes nor writes; the next one looks again
            cur = await office.db.execute(
                "UPDATE stage_runs SET ci_json = ? WHERE id = ? AND ci_json = ?", (json.dumps(state, ensure_ascii=False), srun.id, before)
            )
            if cur.rowcount != 1:
                log.info("CI of %s changed meanwhile: this pass is dropped", ticket.key)
                return None
            office.bus.publish("ticket.stage", ticket_id=ticket.id, stage=ticket.stage)
        if step == ci.WAKE:
            return await self._wake(ticket, srun, head, red, errors, len(state["rounds"]))
        if step == ci.CARD:
            return await self._card(ticket, srun, head, red, errors)
        return None

    async def _wake(self, ticket: Ticket, srun: StageRun, head: str, red: list[dict[str, Any]], errors: str, round_n: int) -> str:
        office = self.office
        names = "\n".join(f"- {c['name']}" + (f": {c['description']}" if c.get("description") else "") + (f" ({c['url']})" if c.get("url") else "") for c in red)
        await office.tickets.add_comment(
            ticket.id, f"🔴 CI đỏ trên commit {head[:10]} (vòng {round_n}/{ci.MAX_ROUNDS}):\n{names}", author_kind="system", author_id=None
        )
        await office.audit.record("stage:ci", "wake", ticket_id=ticket.id, target=ticket.key, detail={"commit": head, "round": round_n, "stage_run_id": srun.id})
        if ticket.assignee_actor_id:
            payload = {"ci": errors, "commit": head, "round": round_n, "limit": ci.MAX_ROUNDS}
            await office.wakes.enqueue(ticket.assignee_actor_id, WakeSource.COMMENT, ticket_id=ticket.id, payload=payload)
            office.scheduler.kick()
        return f"{ticket.key}: CI đỏ, vòng {round_n}/{ci.MAX_ROUNDS}"

    async def _card(self, ticket: Ticket, srun: StageRun, head: str, red: list[dict[str, Any]], errors: str) -> str:
        office = self.office
        payload = {
            "ticket": ticket.key,
            "title": ticket.title,
            "stage": "pr",
            "stage_run_id": srun.id,
            "commit": head,
            "limit": ci.MAX_ROUNDS,
            "failed": [{"name": c["name"], "description": c.get("description") or "", "url": c.get("url") or ""} for c in red],
            "errors": errors,
        }
        await office.interactions.create(InteractionKind.CI_RED, payload, ticket_id=ticket.id)
        await office.audit.record("stage:ci", "card", ticket_id=ticket.id, target=ticket.key, detail={"commit": head, "stage_run_id": srun.id})
        await office.tickets.add_comment(
            ticket.id,
            f"⛔ CI vẫn đỏ trên commit {head[:10]} sau {ci.MAX_ROUNDS} vòng AI sửa ({', '.join(c['name'] for c in red)}): cần người xem.",
            author_kind="system",
            author_id=None,
        )
        return f"{ticket.key}: CI đỏ, chờ người"
