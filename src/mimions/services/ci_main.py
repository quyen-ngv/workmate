"""CI on a project's main branch, delivered by a code host webhook (AO-39): a red check becomes a quick ticket with the
filtered errors and starts at once; red again on another commit comments on that ticket while it is open; passing on a
re-run of a red commit marks it flaky. Only projects with `Project.ci_tickets` on; GitHub and Bitbucket Cloud say which
check an event is about (`WebhookEvent.check`).

What was done for a check is kept with its ticket (`work_products` kind `ci_main`, see domain/ci_main.py), and one lock
covers read-decide-write: two deliveries of one result at the same moment make one ticket.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mimions.domain import ci_main
from mimions.domain.errors import OfficeError
from mimions.domain.ids import utcnow
from mimions.ports.code import CiCheck, RepoRef, WebhookEvent
from mimions.ports.connection import ConnectorError

from .atlassian import ConnectedCodeHost
from .check_errors import render_ci
from .webhooks import _is_project_repo

if TYPE_CHECKING:
    from mimions.app import Office
    from mimions.domain.work import Project, Ticket

log = logging.getLogger(__name__)

TEMPLATE = "quick"


@dataclass(frozen=True)
class _Delivery:
    """One check result of one event, for one project that follows the repository."""

    host: ConnectedCodeHost
    project: Project
    event: WebhookEvent
    check: CiCheck

    @property
    def key(self) -> str:
        return ci_main.key(self.host.spec.id, self.event.repo, self.event.check_key or self.check.name)


class MainCiTickets:
    def __init__(self, office: Office) -> None:
        self.office = office
        self._lock = asyncio.Lock()

    async def on_event(self, connection_id: str, event: WebhookEvent) -> str:
        """One CI event. Returns what was done ("AO-7 created", "AO-7: lần thứ 2"…), "" when nothing."""
        check = event.check
        if check is None or not check.name or check.state not in (ci_main.FAILED, ci_main.PASSED):
            return ""
        projects = [p for p in await self.office.projects.list() if p.ci_tickets and _is_project_repo(p, connection_id, event.repo)]
        if not projects:
            return ""
        host = await self._host(connection_id, event.repo)
        if host is None:
            return ""
        done: list[str] = []
        for project in projects:
            delivery = _Delivery(host=host, project=project, event=event, check=check)
            if not await self._on_main(delivery):
                continue
            async with self._lock:
                said = await self._apply(delivery)
            if said:
                done.append(said)
        return "; ".join(done)

    async def _host(self, connection_id: str, repo: str) -> ConnectedCodeHost | None:
        spec = await self.office.connections.get(connection_id)
        if spec is None:
            return None
        try:
            adapter = await self.office.connections.adapter(connection_id)
        except ConnectorError:
            return None
        return ConnectedCodeHost(spec, adapter, repo=RepoRef(connection=connection_id, slug=repo))

    @staticmethod
    async def _on_main(delivery: _Delivery) -> bool:
        """Is the event's commit on the project's main branch? An event naming no branch (a GitHub commit status)
        counts when the commit is the head of the main branch now."""
        event, branch = delivery.event, delivery.project.main_branch
        if event.ref:
            return event.ref == branch
        try:
            head = await delivery.host.head(event.repo, branch)
        except OfficeError as exc:
            log.warning("head of %s %s: %s", event.repo, branch, exc)
            return False
        return bool(head) and head == event.commit

    async def _apply(self, delivery: _Delivery) -> str:
        """Read the record of the open ticket for the check, decide, then do it and keep the new record."""
        office = self.office
        row = await office.db.fetchone(
            "SELECT w.id, w.ticket_id, w.metadata_json FROM work_products w JOIN tickets t ON t.id = w.ticket_id "
            "WHERE w.kind = 'ci_main' AND w.ref = ? AND t.project_id = ? AND t.status NOT IN ('done', 'cancelled') ORDER BY w.id DESC LIMIT 1",
            (delivery.key, delivery.project.id),
        )
        record = json.loads(row["metadata_json"]) if row else None
        step = ci_main.decide(record, delivery.check.state, delivery.event.commit)
        if step == ci_main.NOTHING:
            return ""
        state = ci_main.after(record, step, delivery.event.commit)
        if step == ci_main.CREATE:
            return await self._create(delivery, state)
        await office.db.execute("UPDATE work_products SET metadata_json = ? WHERE id = ?", (json.dumps(state), row["id"]))
        ticket = await office.tickets.get(row["ticket_id"])
        if step == ci_main.COMMENT:
            return await self._comment(delivery, ticket, len(state["red"]))
        return await self._flaky(delivery, ticket)

    async def _create(self, delivery: _Delivery, state: dict[str, Any]) -> str:
        office = self.office
        event, check = delivery.event, delivery.check
        errors = await self._errors(delivery)
        link = f" — {check.url}" if check.url else ""
        description = (
            f"CI nhánh chính đỏ, office tự tạo ticket.\n\n- Repo: {event.repo}\n- Nhánh: {delivery.project.main_branch}\n- Commit: {event.commit}\n"
            f"- Check: {check.name}{link}\n\nLỗi (đã lọc):\n{errors}"
        )
        title = ci_main.red_title(check.name, event.repo)
        ticket = await office.tickets.create(
            title, description=office.redact(description), project_id=delivery.project.id, created_by=f"ci:{delivery.host.spec.id}"
        )
        await office.db.execute(
            "INSERT INTO work_products(ticket_id, kind, ref, metadata_json, created_at) VALUES (?, 'ci_main', ?, ?, ?)",
            (ticket.id, delivery.key, json.dumps(state), utcnow()),
        )
        await office.stages.start(ticket.id, template=TEMPLATE, by="ci", team_id=delivery.project.team_id)
        await office.audit.record("ci:main", "created", ticket_id=ticket.id, target=ticket.key, detail={"check": check.name, "commit": event.commit})
        return f"{ticket.key} created"

    async def _comment(self, delivery: _Delivery, ticket: Ticket, count: int) -> str:
        office = self.office
        event, check = delivery.event, delivery.check
        errors = await self._errors(delivery)
        link = f" ({check.url})" if check.url else ""
        body = f"🔴 CI đỏ lần thứ {count}: {check.name} trên commit {event.commit}{link}\n{errors}"
        await office.tickets.add_comment(ticket.id, office.redact(body).rstrip(), author_kind="system", author_id=None)
        await office.audit.record("ci:main", "commented", ticket_id=ticket.id, target=ticket.key, detail={"check": check.name, "commit": event.commit})
        return f"{ticket.key}: lần thứ {count}"

    async def _flaky(self, delivery: _Delivery, ticket: Ticket) -> str:
        office = self.office
        event, check = delivery.event, delivery.check
        title = ci_main.flaky_title(check.name, event.repo)
        await office.db.execute("UPDATE tickets SET title = ?, updated_at = ? WHERE id = ?", (title, utcnow(), ticket.id))
        body = f"♻️ flaky: qua khi chạy lại — {check.name} trên commit {event.commit} đã qua"
        await office.tickets.add_comment(ticket.id, body, author_kind="system", author_id=None)
        office.bus.publish("ticket.updated", ticket=(await office.tickets.get(ticket.id)).model_dump())
        await office.audit.record("ci:main", "flaky", ticket_id=ticket.id, target=ticket.key, detail={"check": check.name, "commit": event.commit})
        return f"{ticket.key}: flaky"

    async def _errors(self, delivery: _Delivery) -> str:
        """The failed check as the AI reads it (name, state · description · link, the host's error lines), secrets masked."""
        office = self.office
        check = delivery.check
        try:
            errors = await delivery.host.ci_errors(delivery.event.repo, check.model_dump())
        except OfficeError as exc:  # the ticket is still made, with what the event itself says
            log.warning("errors of check %s on %s: %s", check.name, delivery.event.repo, exc)
            errors = ""
        shown = {**check.model_dump(), "description": office.redact(check.description), "errors": office.redact(errors)}
        return render_ci([shown])
