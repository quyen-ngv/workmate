"""JSON API for team copilot: people, teams, the stage board (sidebar), stage controls and run activity."""

from __future__ import annotations

import difflib
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, Field

from minions.app import Office
from minions.domain import ci, toolchains
from minions.domain.errors import NotFound, OfficeError
from minions.domain.queue import order_board
from minions.domain.stage import TEMPLATE_TITLES, default_templates, stage_marks
from minions.domain.team import LOCAL_OWNER_ID, MCP_DEFAULT_ALLOWED, TeamSettings
from minions.domain.work import InteractionKind, Priority, TicketStatus
from minions.engine.activity import doing
from minions.runtimes import kiro_acp
from minions.runtimes.kiro_acp import KiroAcpRuntime
from minions.services.docflow import pack_templates
from minions.services.models import EFFORTS, clean_choice, ticket_models, with_choice
from minions.services.stages import WAITING_KINDS, stage_title


class LinkBody(BaseModel):
    other: str
    relation: str = "relates"
    remove: bool = False


class TeamBody(BaseModel):
    name: str
    jira_project_key: str | None = None
    confluence_space: str | None = None
    settings: TeamSettings | None = None


class TaskBody(BaseModel):
    title: str
    description: str = ""
    template: str = "code"
    team_id: str | None = None
    owner_user_id: str | None = None
    project_id: str | None = None
    mode: str | None = None
    model: str | None = None  # None / "" = Settings › AI
    effort: str | None = None
    priority: Priority = Priority.MEDIUM


class PriorityBody(BaseModel):
    priority: Priority


class ModelsBody(BaseModel):
    stage: str | None = None  # None = the ticket's own choice
    model: str | None = None  # None / "" = remove the choice
    effort: str | None = None


class ControlBody(BaseModel):
    cmd: str  # pause | resume | retry | stop | steer | merged | reopen | waive | force
    text: str = ""
    stage: str = ""  # reopen: the stage to go back to
    check: str = ""  # waive: the check to count as passed (text = the reason)
    status: str = ""  # force: the status to set (text = the reason)


CLOSED = (TicketStatus.DONE, TicketStatus.CANCELLED)
CLOSED_PAGE = 20  # closed tickets per sidebar page
CLOSED_MAX = 50
# a ticket without a workflow is on VIỆC while it runs, waits to run or waits for a person (AO-92 BR-1, AO-52);
# StageService._without_workflow_active says the same for its status
BOARD_WITHOUT_WORKFLOW = (
    "(EXISTS (SELECT 1 FROM runs r WHERE r.ticket_id = t.id AND r.status = 'running')"
    " OR EXISTS (SELECT 1 FROM wake_requests w WHERE w.ticket_id = t.id AND w.actor_id = t.assignee_actor_id AND w.status = 'pending')"
    " OR t.status IN ('in_progress', 'in_review')"
    " OR EXISTS (SELECT 1 FROM interactions i WHERE i.ticket_id = t.id AND i.status = 'pending'"
    f" AND i.kind IN ({','.join('?' * len(WAITING_KINDS))})))"
)  # its parameters: WAITING_KINDS
ARTIFACT_KINDS = ("screenshot", "video", "trace", "report", "file")


NAME_HEADER = "x-minions-name"  # the display name this browser set (optional; sidebar, under the logo)
NAME_MAX = 60
DOCS_TTL_S = 5.0  # how long the documents panel of a ticket is reused when nothing it is made from changed


async def acting_user(request: Request, office: Office) -> str:
    """Who a web request acts as: the display name this browser set (header X-Minions-Name), else the machine's owner.
    A label for the history, not authentication: anyone may approve anything, and whoever approved is recorded."""
    name = " ".join(unquote(request.headers.get(NAME_HEADER) or "").split())[:NAME_MAX]
    return name or LOCAL_OWNER_ID


def _rest_lines(body: str, items: list[Any]) -> list[str]:
    """The lines of a document that belong to no item (headings of sections, free text, tables)."""
    ids = {i.id for i in items}
    inside = Counter(line.strip() for i in items for line in i.body.splitlines()[1:] if line.strip())
    out = []
    for line in body.splitlines():
        head = re.match(r"\s*(?:#{1,6}\s+|[-*]\s+)?(?:\*\*|__)?([A-Za-z]+-[A-Za-z0-9.]+)", line)
        if head and head.group(1).rstrip(".") in ids:
            continue
        key = line.strip()
        if key and inside[key] > 0:
            inside[key] -= 1
            continue
        out.append(line)
    return out


def doc_diff(old_body: str, new_body: str, doctype: str | None, pack: Any) -> dict[str, Any]:
    """What changed between two revisions of a document: items added / changed / removed by id with both texts
    (Doc Core's parser tells which), and a line diff of everything that is not an item."""
    from minions.doccore import impact, parse

    items: list[dict[str, Any]] = []
    old_rest, new_rest = old_body.splitlines(), new_body.splitlines()
    if doctype is not None:
        old, new = parse(old_body, doctype, pack), parse(new_body, doctype, pack)
        before, after = {i.id: i for i in old.items}, {i.id: i for i in new.items}
        changed = impact(old, new)
        for item_id in [i for i in after if i in changed] + [i for i in before if i in changed and i not in after]:
            a, b = before.get(item_id), after.get(item_id)
            ref = b or a
            items.append({
                "id": item_id, "kind": ref.kind, "title": ref.title, "change": "added" if a is None else "removed" if b is None else "changed",
                "old": a.body if a else "", "new": b.body if b else "",
            })  # fmt: skip
        old_rest, new_rest = _rest_lines(old_body, old.items), _rest_lines(new_body, new.items)
    rest = [line for line in difflib.unified_diff(old_rest, new_rest, lineterm="", n=2) if not line.startswith(("---", "+++"))]
    return {"items": items, "rest": rest, "same": not items and not rest}


def register(app: FastAPI, office: Office) -> None:
    teams = office.teams
    docs_cache: dict[int, tuple[float, tuple[Any, ...], Any]] = {}

    @app.middleware("http")
    async def drop_docs_cache(request: Request, call_next: Any) -> Any:
        # anything a person does on the web (an answer, an accepted difference, a control) shows at once
        if request.method not in ("GET", "HEAD"):
            docs_cache.clear()
        return await call_next(request)

    async def docs_panel(ticket: Any) -> Any:
        """`office.docs.panel` re-reads and re-checks every document of the ticket and of its tasks; the page asks for
        it on every live event. Reused for a few seconds while the ticket, its documents and its tasks are unchanged."""
        row = await office.db.fetchone(
            "SELECT (SELECT COALESCE(SUM(revision), 0) || ':' || COALESCE(SUM(approved_revision), 0) || ':' || COUNT(*) || ':' || COALESCE(MAX(updated_at), '')"
            " FROM documents WHERE ticket_id = ? OR ticket_id = ? OR ticket_id IN (SELECT id FROM tickets WHERE parent_id = ?)) AS docs,"
            " (SELECT COUNT(*) || ':' || COALESCE(MAX(updated_at), '') FROM tickets WHERE parent_id = ?) AS kids",
            (ticket.id, ticket.parent_id or 0, ticket.id, ticket.id),
        )
        sig = (ticket.updated_at, ticket.stage, ticket.status.value, row["docs"] if row else "", row["kids"] if row else "")
        hit = docs_cache.get(ticket.id)
        now = time.monotonic()
        if hit and hit[1] == sig and now - hit[0] < DOCS_TTL_S:
            return hit[2]
        panel = await office.docs.panel(ticket)
        docs_cache[ticket.id] = (now, sig, panel)
        if len(docs_cache) > 200:
            for old in sorted(docs_cache, key=lambda k: docs_cache[k][0])[:100]:
                docs_cache.pop(old, None)
        return panel

    # ---- the team ---------------------------------------------------------------------------------

    def team_view(team: Any) -> dict[str, Any]:
        """A team as the API shows it: its MCP servers without any secret value (an old entry may hold one inline)."""
        view = team.model_dump()
        view["settings"]["mcp_servers"] = {s["name"]: s for s in office.mcp_servers.list(team)}
        return view

    @app.get("/api/team")
    async def team_settings() -> dict[str, Any]:
        team = await teams.get_team(str(await teams.default_team_id(create=True)))  # the office's one team
        return {"teams": [team_view(team)], "templates": [*default_templates(), *pack_templates()], "template_titles": TEMPLATE_TITLES}

    @app.put("/api/teams/{team_id}")
    async def edit_team(team_id: str, body: TeamBody) -> dict[str, Any]:
        team = await teams.get_team(team_id)
        # MCP servers change only through /api/teams/{id}/mcp (their secrets are stored apart): kept as they are here
        settings = body.settings.model_copy(update={"mcp_servers": team.settings.mcp_servers}) if body.settings else team.settings
        updated = team.model_copy(
            update={
                "name": body.name.strip() or team.name,
                "jira_project_key": (body.jira_project_key or "").strip().upper() or None,
                "confluence_space": body.confluence_space,
                "settings": settings,
            }
        )
        return team_view(await teams.update_team(updated))

    # ---- a team's outside MCP servers (services/mcp_servers.py) --------------------------------------------

    @app.get("/api/teams/{team_id}/mcp")
    async def mcp_list(team_id: str) -> dict[str, Any]:
        team = await teams.get_team(team_id)
        return {"team": {"id": team.id, "name": team.name}, "servers": office.mcp_servers.list(team), "default_allowed_tools": list(MCP_DEFAULT_ALLOWED)}

    @app.put("/api/teams/{team_id}/mcp/{name}")
    async def mcp_save(team_id: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        """Body: the server (domain/team.py McpServer) plus `secrets: {name: value}`; an empty value keeps the stored one."""
        team = await teams.get_team(team_id)
        server = {k: v for k, v in body.items() if k not in ("secrets", "name", "state", "reason")}
        for part in ("secret_env", "secret_headers"):  # also accepted as shown by GET: {NAME: is it set}
            if isinstance(server.get(part), dict):
                server[part] = list(server[part])
        secrets = body.get("secrets")
        if secrets is not None and not isinstance(secrets, dict):
            raise HTTPException(422, "secrets: phải là {tên: giá trị}")
        team = await office.mcp_servers.save(team, name, server, secrets)
        return {"servers": office.mcp_servers.list(team)}

    @app.delete("/api/teams/{team_id}/mcp/{name}")
    async def mcp_remove(team_id: str, name: str) -> dict[str, Any]:
        team = await office.mcp_servers.remove(await teams.get_team(team_id), name)
        return {"servers": office.mcp_servers.list(team)}

    @app.post("/api/teams/{team_id}/mcp/{name}/test")
    async def mcp_test(team_id: str, name: str) -> dict[str, Any]:
        return await office.mcp_servers.test(await teams.get_team(team_id), name)

    # ---- board (sidebar) ----------------------------------------------------------------------------------

    async def slots_view() -> dict[str, Any]:
        """"Đang chạy n/m" (AO-92 BR-4): the ticket runs holding a slot, chat runs left out, and the scheduler's cap now."""
        busy = [b for b in office.scheduler.busy() if b["kind"] == "ticket"]
        ids = [b["ticket_id"] for b in busy]
        found = await office.db.fetchall(f"SELECT id, key, title FROM tickets WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
        tickets = {r["id"]: r for r in found}
        runs = [
            {"ticket": tickets[b["ticket_id"]]["key"], "title": tickets[b["ticket_id"]]["title"], "run_id": b["run_id"]}
            for b in busy
            if b["ticket_id"] in tickets
        ]
        return {"running": len(busy), "capacity": office.scheduler.capacity, "runs": runs}

    @app.get("/api/board")
    async def board(
        viewer: str = LOCAL_OWNER_ID, closed: bool = False, kind: str | None = None, limit: int = CLOSED_PAGE, offset: int = 0
    ) -> dict[str, Any]:
        """Tickets running through stages, each with its derived status; "needs you" for the viewer. Tickets waiting in
        a project queue come after the others, each chain in the order it runs (AO-15).
        `closed=true`: one page of done/cancelled tickets instead (`kind=done|cancelled`: only that one), read from the
        tickets table only (no derived status)."""
        if kind is not None and kind not in (s.value for s in CLOSED):
            raise HTTPException(422, "kind phải là done hoặc cancelled")
        shown = [s.value for s in CLOSED if kind in (None, s.value)]
        closed_where = f"stage IS NOT NULL AND status IN ({','.join('?' * len(shown))})"
        closed_args: list[Any] = shown
        counts = {
            r["status"]: r["n"]
            for r in await office.db.fetchall(
                f"SELECT status, COUNT(*) AS n FROM tickets WHERE stage IS NOT NULL AND status IN ({','.join('?' * len(CLOSED))}) GROUP BY status",
                [s.value for s in CLOSED],
            )
        }
        done_count, cancelled_count = counts.get(TicketStatus.DONE.value, 0), counts.get(TicketStatus.CANCELLED.value, 0)
        closed_count = done_count + cancelled_count
        if closed:
            limit = max(1, min(limit, CLOSED_MAX))
            offset = max(0, offset)
            page = await office.db.fetchall(
                "SELECT id, key, title, team_id, stage, stage_template, status, updated_at FROM tickets"
                f" WHERE {closed_where} ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                [*closed_args, limit + 1, offset],
            )
            return {
                "tickets": [
                    {
                        "id": r["id"], "ticket": r["key"], "title": r["title"], "team_id": r["team_id"], "stage": r["stage"],
                        "stage_title": stage_title(r["stage"]), "template": r["stage_template"], "updated_at": r["updated_at"],
                        "ticket_status": r["status"], "status": r["status"],
                    }
                    for r in page[:limit]
                ],
                "has_more": len(page) > limit,
                "limit": limit,
                "offset": offset,
                "closed_count": closed_count,
                "done_count": done_count,
                "cancelled_count": cancelled_count,
            }
        statuses = [s for s in TicketStatus if s not in CLOSED]
        open_where = f"t.status IN ({','.join('?' * len(statuses))})"
        open_args = [s.value for s in statuses]
        # a done ticket too while what its run after it proposes waits for a person (AO-78)
        rows = await office.db.fetchall(
            f"SELECT id FROM tickets t WHERE ({open_where} AND (stage IS NOT NULL OR {BOARD_WITHOUT_WORKFLOW}))"
            " OR EXISTS (SELECT 1 FROM interactions i WHERE i.ticket_id = t.id AND i.status = 'pending' AND i.kind = ?)"
            " ORDER BY updated_at DESC LIMIT 300",
            [*open_args, *WAITING_KINDS, InteractionKind.REVIEW_LEARNED.value],
        )
        # waiting for their date only: under "Đang hẹn", not on VIỆC (AO-92 BR-3)
        scheduled = await office.db.fetchall(
            f"SELECT key AS ticket, title, due_at FROM tickets t WHERE {open_where} AND stage IS NULL AND due_at IS NOT NULL"
            f" AND NOT {BOARD_WITHOUT_WORKFLOW} ORDER BY due_at, id",
            [*open_args, *WAITING_KINDS],
        )
        queue = await office.tickets.queue_positions()
        items = []
        for row in rows:
            ticket = await office.tickets.get(row["id"])
            st = await office.stages.status(ticket, viewer=viewer, queue=queue)
            last = await office.runs.last_activity(st["run_id"]) if st["run_id"] else None
            # what it does in a few words and the tool it waits for (AO-16): the sidebar never shows a raw pattern
            waiting = office.runs.activity.waiting(st["run_id"]) if st["run_id"] else None
            items.append({
                **st, "id": ticket.id, "team_id": ticket.team_id, "updated_at": ticket.updated_at, "activity": last, "waiting": waiting,
                "doing": doing(last, st["steps"]) if st["run_id"] else None,
            })  # fmt: skip
        backlog_count, backlog = await office.proposals.backlog()
        return {
            "tickets": order_board(items, queue),
            "scheduled": scheduled,
            "slots": await slots_view(),
            "needs_you": sum(1 for i in items if i["needs_viewer"]),
            "closed_count": closed_count,
            "done_count": done_count,
            "cancelled_count": cancelled_count,
            "backlog_count": backlog_count,
            "backlog": backlog,
            "projects": [{"id": p.id, "name": p.name} for p in await office.projects.list()],  # choices on proposal cards
            "quota_hold": office.scheduler.quota_hold(),  # the page's band while new ticket runs wait for the quota (AO-79)
            "restart_hold": office.self_improve.hold_view(),  # the band while a merged change waits for its restart (AO-83)
        }

    # ---- stages ----------------------------------------------------------------------------------------------

    @app.post("/api/tasks")
    async def new_task(body: TaskBody, request: Request) -> dict[str, Any]:
        """Create a ticket and start it on a stage template in one step (what /task does on Telegram)."""
        title = body.title.strip()
        if not title:
            raise HTTPException(422, "Cần tiêu đề")
        chosen = clean_choice(body.model, body.effort)  # before the ticket exists: a wrong effort creates nothing
        await office.providers.check_tools(chosen.get("model"))  # nor a model without tool calling (AO-69 Q5)
        by = await acting_user(request, office)
        ticket = await office.tickets.create(
            title[:200], description=body.description or title, project_id=body.project_id or office.chat.default_project_id, created_by=by,
            priority=body.priority,
        )
        if chosen:
            await office.tickets.set_models(ticket.id, chosen)
        ticket = await office.stages.start(
            ticket.id, template=body.template, by=by, team_id=body.team_id, owner_user_id=body.owner_user_id or (by if by != LOCAL_OWNER_ID else None), mode=body.mode
        )
        office.scheduler.kick()
        return ticket.model_dump()

    @app.post("/api/tickets/{key}/backlog/start")
    async def start_backlog(key: str, request: Request) -> dict[str, Any]:
        """The "Bắt đầu" button of the sidebar's Backlog list (SI-24): run the ticket's suggested workflow."""
        ticket = await office.proposals.start_backlog(key, by=await acting_user(request, office))
        office.scheduler.kick()
        return ticket.model_dump()

    async def card_rights(ticket: Any, viewer: str) -> dict[str, Any]:
        """Per pending card of the ticket: anyone may answer it; `approved` = the person looking already approved it."""
        return {
            item.id: {"may_answer": True, "approved": any(a.get("by") == viewer for a in item.payload.get("approvals") or [])}
            for item in await office.interactions.pending(ticket_id=ticket.id)
        }

    @app.get("/api/tickets/{key}/stage")
    async def stage(key: str, request: Request) -> dict[str, Any]:
        ticket = await office.tickets.get(key)
        if not ticket.stage:
            raise HTTPException(404, f"{ticket.key} không chạy theo quy trình giai đoạn")
        template = await office.stages.template_of(ticket)
        shape = template.model_dump()
        for s in shape["stages"]:
            s["title"] = s["title"] or stage_title(s["id"])  # the reopen sheet shows names, sends ids
        viewer = await acting_user(request, office)
        runs = await office.stages.runs(ticket.id)
        return {
            "status": await office.stages.status(ticket, viewer=viewer),
            "viewer": viewer,
            "cards": await card_rights(ticket, viewer),
            "template": shape,
            "marks": stage_marks([s.id for s in template.stages], ticket, runs),
            "stage_runs": [r.model_dump() for r in runs],
            "review": await office.stages.last_review(ticket.id),
            "review_acs": await office.stages.review_acs(ticket.id),
            "ui_evidence": await office.stages.ui_evidence(ticket.id),
            "merge": await office.merges.panel(ticket.key) if ticket.stage == "pr" else {"available": False},
            # CI of the pull request's head commit, kept on the current stage pr run (AO-26)
            "ci": ci.view(next((r.ci for r in reversed(runs) if r.stage == "pr"), {})) if ticket.stage == "pr" and ticket.pr_url else None,
            "budget": await office.budget.state(ticket),
            "docs": await docs_panel(ticket),
        }

    @app.get("/api/tickets/{key}/documents/{doc}/diff")
    async def document_diff(key: str, doc: str, to: int | None = None, since: str = "", start: int | None = Query(None, alias="from")) -> dict[str, Any]:
        """Two revisions of a document side by side for the approver: `from` → `to` (default: the current one).
        Without `from`: the revision that existed at `since` (the moment it was sent back), else the approved
        revision, else the one before."""
        ticket = await office.tickets.get(key)
        current = await office.tickets.get_document(ticket.id, doc)
        if current is None:
            raise NotFound(f"{ticket.key} không có tài liệu {doc}")
        to = to or current.revision
        basis = "bản bạn chọn"
        if start is None and since:
            row = await office.db.fetchone(
                "SELECT MAX(revision) AS r FROM document_revisions WHERE ticket_id = ? AND key = ? AND created_at <= ? AND revision < ?", (ticket.id, doc, since, to)
            )
            start, basis = (row or {}).get("r"), "bản lúc bị trả lại"
        if start is None and current.approved_revision and current.approved_revision < to:
            start, basis = current.approved_revision, "bản đã duyệt"
        if start is None:
            start, basis = to - 1, "bản trước"
        if start < 1 or start >= to:
            raise NotFound(f"Chưa có bản nào trước bản {to} của {doc} để so")
        bodies = {}
        for revision in (start, to):
            row = await office.db.fetchone("SELECT body FROM document_revisions WHERE ticket_id = ? AND key = ? AND revision = ?", (ticket.id, doc, revision))
            if row is None:
                raise NotFound(f"{ticket.key} không còn bản {revision} của {doc}")
            bodies[revision] = str(row["body"] or "")
        pack = office.docs.pack_of(ticket)
        doctype = office.docs.doctype_of(doc, pack) if office.docs.applies(ticket) else None
        return {"doc": doc, "from": start, "to": to, "basis": basis, **doc_diff(bodies[start], bodies[to], doctype, pack)}

    @app.get("/api/tickets/{key}/documents/source")
    async def document_source(key: str, path: str) -> dict[str, Any]:
        """A file a document of the ticket (or of its epic) cites on a `Nguồn:` line, for the reader of that document.
        Only a path written in one of those documents, only inside the ticket's workspace or its project folder."""
        ticket = await office.tickets.get(key)
        wanted = path.strip().replace("\\", "/").removeprefix("./")
        owners = [ticket.id] + ([ticket.parent_id] if ticket.parent_id else [])
        cited = False
        for owner in owners:
            cited = cited or any(wanted in d.body for d in await office.tickets.list_documents(owner))
        from minions.codeintel.index import SECRET_NAMES

        if not wanted or not cited or SECRET_NAMES.search(wanted.rsplit("/", 1)[-1]):  # never a key or an .env file, cited or not
            raise NotFound(f"Không tài liệu nào của {ticket.key} dẫn nguồn {path}")
        root = await office.tickets.root_of(ticket.id)
        bases = [(office.settings.workspaces_dir / root.key).resolve()]
        if ticket.project_id:
            project = await office.projects.get(ticket.project_id)
            if project.path:
                bases.append(Path(project.path).resolve())
        secrets_dir = (office.settings.data_dir / "secrets").resolve()
        for base in bases:
            file = (base / wanted).resolve()
            if file.is_relative_to(base) and not file.is_relative_to(secrets_dir) and file.is_file():
                raw = file.read_bytes()
                limit = 512 * 1024
                return {"path": wanted, "text": office.redact(raw[:limit].decode("utf-8", errors="replace")), "truncated": len(raw) > limit}
        raise NotFound(f"Không thấy file {path} trong thư mục code của {ticket.key}")

    @app.post("/api/tickets/{key}/merge/start")
    async def merge_start(key: str, request: Request) -> dict[str, Any]:
        """The "Merge into <main>" button (repos without a code host): merges, tests and passes the gate in the background."""
        return await office.merges.start(key, by=await acting_user(request, office))

    @app.get("/api/tickets/{key}/changes")
    async def ticket_changes(key: str) -> dict[str, Any]:
        """Files / Changes panel: what the ticket's branch changed so far (live, from git)."""
        from minions.engine.workspace import changes

        ticket = await office.tickets.get(key)
        root = await office.tickets.root_of(ticket.id)
        project = await office.projects.get(ticket.project_id) if ticket.project_id else None
        base = project.main_branch if project else "main"
        if ticket.status in CLOSED:
            base = await office.stages.merged_base(root) or base
        return await changes(office.settings.workspaces_dir / root.key, base)

    @app.get("/api/tickets/{key}/artifacts")
    async def ticket_artifacts(key: str) -> list[dict[str, Any]]:
        ticket = await office.tickets.get(key)
        return [p for p in await office.tickets.work_products(ticket.id) if p["kind"] in ARTIFACT_KINDS]

    @app.get("/api/tickets/{key}/artifacts/{product_id}/file")
    async def ticket_artifact_file(key: str, product_id: int) -> FileResponse:
        """The file of one artifact (screenshots in the pr pane and gate card, SI-23): only an artifact of this
        ticket, only from its own folder data_dir/artifacts/<KEY>/."""
        ticket = await office.tickets.get(key)
        row = await office.db.fetchone("SELECT ticket_id, kind, ref FROM work_products WHERE id = ?", (product_id,))
        if row is None or row["ticket_id"] != ticket.id or row["kind"] not in ARTIFACT_KINDS:
            raise NotFound(f"{ticket.key} không có artifact {product_id}")
        folder = (office.settings.data_dir / "artifacts" / ticket.key).resolve()
        path = Path(row["ref"]).resolve()
        if not path.is_relative_to(folder):
            raise HTTPException(403, "artifact nằm ngoài thư mục của ticket")
        if not path.is_file():
            raise NotFound(f"file của artifact {product_id} không còn")
        return FileResponse(path, headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/tickets/{key}/sources")
    async def ticket_sources(key: str) -> list[dict[str, Any]]:
        """The "Nguồn" tab (SI-39): what the ticket names and whether the AI read it. Another team's ticket: key only."""
        ticket = await office.tickets.get(key)
        return await office.sources.list(ticket)

    @app.get("/api/tickets/{key}/sources/file")
    async def ticket_source_file(key: str, path: str) -> dict[str, Any]:
        """A file that is a source of the ticket, from its workspace or project folder only."""
        ticket = await office.tickets.get(key)
        return await office.sources.file_text(ticket, path)

    @app.post("/api/tickets/{key}/control")
    async def control(key: str, body: ControlBody, request: Request) -> dict[str, Any]:
        stages = office.stages
        by = await acting_user(request, office)
        cmd = body.cmd.strip().lower()
        held = False  # the AI reads a comment or a direction only after the open gate card is answered
        if cmd == "pause":
            ticket = await stages.pause(key, by=by)
        elif cmd == "resume":
            ticket = await stages.resume(key, by=by)
        elif cmd == "retry":
            ticket = await stages.retry(key, by=by)
        elif cmd == "stop":
            ticket = await stages.stop(key, by=by, reason=body.text)
        elif cmd == "steer":
            ticket = await stages.steer(key, body.text, by=by)
            held = bool(ticket.stage) and await stages.waits_for_card(ticket)
        elif cmd == "ask":  # a question or a remark for the AI / the author that does not answer the card
            text = body.text.strip()
            if not text:
                raise HTTPException(422, "Câu hỏi trống")
            ticket = await office.tickets.get(key)
            await office.tickets.add_comment(ticket.id, f"❓ {text}", author_kind="user", author_id=await teams.name_of(by))
            held = bool(ticket.stage) and await stages.waits_for_card(ticket)
        elif cmd == "merged":
            ticket = await stages.external_passed(key, "merge", by=by, note=body.text or "PR đã merge")
        elif cmd in ("quick", "full"):
            target = "quick" if cmd == "quick" else "code"
            label = "Sửa nhỏ" if cmd == "quick" else "đầy đủ"
            ticket = await stages.switch_template(key, target, reason=body.text or f"người chọn quy trình {label}", by=by)
        elif cmd == "flow":  # stage = the flow to move to (two flows of the pack that share their beginning)
            ticket = await stages.switch_template(key, body.stage.strip(), reason=body.text or "người đổi quy trình", by=by)
        elif cmd == "approved_script":
            ticket = await stages.external_passed(key, "script", by=by, note=body.text or "đã duyệt")
        elif cmd == "grow":
            ticket = await office.docs.epic_grew(await office.tickets.get(key), body.text, by=by)
        elif cmd == "accept":  # text = the reason, stage = the finding id
            ticket = await office.tickets.get(key)
            await office.docs.accept(ticket, body.stage.strip(), by=by, reason=body.text)
        elif cmd == "reopen":
            current = await office.tickets.get(key)
            if current.status not in CLOSED:
                raise HTTPException(409, f"{current.key} chưa đóng: dùng ↻ hoặc chỉ dẫn cho AI")
            if not body.text.strip():
                raise HTTPException(422, "Cần lý do mở lại")
            ticket = await stages.reopen(key, body.stage.strip(), reason=body.text.strip(), by=by)
        elif cmd == "waive":  # check = the check, text = the reason
            await stages.waive(key, body.check, body.text, by=by)
            ticket = await office.tickets.get(key)
        elif cmd == "force":  # status = the status to set, text = the reason
            if body.status not in TicketStatus._value2member_map_:
                raise HTTPException(422, f"Không có trạng thái '{body.status}' (có: {', '.join(s.value for s in TicketStatus)})")
            ticket = await stages.force_status(key, TicketStatus(body.status), body.text, by=by)
        elif cmd == "front":  # text = the reason (optional): to #1 of its project queue
            await stages.front(key, body.text, by=by)
            ticket = await office.tickets.get(key)
        else:
            raise HTTPException(422, f"không rõ lệnh {body.cmd}")
        office.scheduler.kick()
        return {"ticket": ticket.model_dump(), "status": await stages.status(ticket, viewer=by), "held": held}

    # ---- run activity ---------------------------------------------------------------------------------------

    @app.get("/api/runs/{run_id}/activities")
    async def activities(run_id: str, since_seq: int = 0) -> list[dict[str, Any]]:
        return await office.runs.activities(run_id, since_seq=since_seq)

    @app.get("/api/runs/{run_id}/events/{seq}/view")
    async def activity_view(run_id: str, seq: int) -> dict[str, Any]:
        """What stands behind one activity line: the full command or edit and its result."""
        view = await office.runs.view(run_id, seq)
        if view is None:
            raise NotFound("Không có sự kiện này")
        return view

    @app.get("/api/runs/{run_id}/refs/{name}")
    async def run_ref(run_id: str, name: str) -> PlainTextResponse:
        """A large output referenced from an activity (check log, command output). Names are flat, no paths."""
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,120}", name) or not re.fullmatch(r"[A-Za-z0-9_\-]{1,80}", run_id):
            raise HTTPException(422, "bad name")
        path = (office.settings.runs_dir / run_id / name).resolve()
        if not path.is_relative_to(office.settings.runs_dir.resolve()) or not path.is_file():
            raise NotFound(f"{name} không tồn tại")
        return PlainTextResponse(office.redact(path.read_text(encoding="utf-8", errors="replace")))


class RuleBody(BaseModel):
    title: str
    body: str = ""
    kind: str = "guideline"
    scope: str = "global"
    stage: str = "any"
    spec: dict[str, Any] = Field(default_factory=dict)
    activate: bool = True


def register_rules(app: FastAPI, office: Office) -> None:
    rules = office.rules

    @app.get("/api/rules")
    async def list_rules(scope: str | None = None, status: str | None = None, kind: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
        found = await rules.search(q, limit=50, active_only=False) if q else await rules.list(scope=scope, status=status, kind=kind)
        return [r.model_dump() for r in found]

    @app.get("/api/rules/{rule_id}")
    async def get_rule(rule_id: str) -> dict[str, Any]:
        return {"rule": (await rules.get(rule_id)).model_dump(), "versions": await rules.versions(rule_id)}

    @app.post("/api/rules")
    async def add_rule(body: RuleBody) -> dict[str, Any]:
        rule = await rules.propose(
            title=body.title, body=body.body, kind=body.kind, scope=body.scope, stage=body.stage, spec=body.spec, by=LOCAL_OWNER_ID, activate=body.activate
        )
        return rule.model_dump()

    @app.put("/api/rules/{rule_id}")
    async def edit_rule(rule_id: str, body: RuleBody) -> dict[str, Any]:
        return (await rules.update(rule_id, by=LOCAL_OWNER_ID, title=body.title, body=body.body, spec=body.spec, stage=body.stage)).model_dump()

    @app.post("/api/rules/{rule_id}/approve")
    async def approve_rule(rule_id: str) -> dict[str, Any]:
        return (await rules.approve(rule_id, by=LOCAL_OWNER_ID)).model_dump()

    @app.post("/api/rules/{rule_id}/disable")
    async def disable_rule(rule_id: str) -> dict[str, Any]:
        return (await rules.disable(rule_id, by=LOCAL_OWNER_ID)).model_dump()

    # ---- links between tickets, the documents repository ---------------------------------------------------

    @app.get("/api/tickets/{key}/links")
    async def ticket_links(key: str) -> list[dict[str, Any]]:
        return await office.links.view(await office.tickets.get(key))

    @app.post("/api/tickets/{key}/links")
    async def ticket_link(key: str, body: LinkBody, request: Request) -> list[dict[str, Any]]:
        ticket, other = await office.tickets.get(key), await office.tickets.get(body.other.strip())
        if body.remove:
            await office.links.remove(ticket, other, body.relation)
        else:
            await office.links.add(ticket, other, body.relation, by=await acting_user(request, office) or LOCAL_OWNER_ID)
        office.docrepo.touch(ticket.id)
        return await office.links.view(ticket)

    @app.get("/api/copilot")
    async def copilot_chat(after: int = 0) -> dict[str, Any]:
        """The start screen: the direct chat with the office AI (created on first visit), its messages, and the cards
        it opened in this chat (ticket proposals, questions) that wait for an answer."""
        ai = await office.ensure_ai()
        conv = await office.chat.dm(ai.id)
        pending = [i.model_dump() for i in await office.interactions.pending() if i.payload.get("conversation_id") == conv.id]
        running = await office.db.fetchone("SELECT id FROM runs WHERE conversation_id = ? AND status = 'running' LIMIT 1", (conv.id,))
        return {
            "conversation": conv.model_dump(), "ai": {"id": ai.id, "name": ai.name},
            "messages": [m.model_dump() for m in await office.chat.messages(conv.id, after_id=after, limit=200)],
            "pending": pending, "thinking": running is not None,
        }

    @app.post("/api/copilot/stop")
    async def copilot_stop() -> dict[str, Any]:
        """Stop the answer being written in the start chat (the text so far is kept as the reply)."""
        ai = await office.ensure_ai()
        conv = await office.chat.dm(ai.id)
        running = await office.db.fetchone("SELECT id FROM runs WHERE conversation_id = ? AND status = 'running' LIMIT 1", (conv.id,))
        if running is None:
            return {"stopped": False}
        await office.scheduler.stop_run(str(running["id"]))
        return {"stopped": True, "run_id": running["id"]}

    @app.get("/api/docs-repo")
    async def docs_repo() -> dict[str, Any]:
        return await office.docrepo.status()

    @app.post("/api/docs-repo/sync")
    async def docs_repo_sync() -> dict[str, Any]:
        return {**await office.docrepo.sync(full=True), "status": await office.docrepo.status()}

    @app.get("/api/docs-repo/search")
    async def docs_repo_search(q: str, under: str = "", limit: int = 20) -> list[dict[str, Any]]:
        return await office.docrepo.search(q, under=under, limit=limit)

    @app.get("/api/docs-repo/file")
    async def docs_repo_file(path: str, heading: str = "") -> dict[str, Any]:
        return await office.docrepo.read(path, heading=heading)

    @app.get("/api/kb")
    async def kb(team_id: str | None = None, status: str | None = None, kind: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
        if q:
            items = await office.knowledge.search(q, team_id=team_id, limit=50)
        else:
            items = await office.knowledge.list(team_id=team_id, status=status, kind=kind)
        return [i.model_dump() for i in items if i.status != "rejected" or status == "rejected"]

    @app.post("/api/kb/{item_id}/status")
    async def kb_status(item_id: int, body: dict[str, Any]) -> dict[str, Any]:
        return (await office.knowledge.set_status(item_id, str(body.get("status") or ""), by=LOCAL_OWNER_ID)).model_dump()

    @app.get("/api/memories")
    async def memories() -> list[dict[str, Any]]:
        """Every memory in use, so a person can see what goes into prompts (AO-105)."""
        return await office.memory.active()

    @app.post("/api/memories/{memory_id}/forget")
    async def memory_forget(memory_id: int) -> dict[str, Any]:
        """A person drops a wrong or stale memory: soft delete, out of prompts and searches from now on."""
        memory = await office.memory.forget(memory_id)
        await office.audit.record("memory:forget", "deleted", target=str(memory_id), detail={"by": LOCAL_OWNER_ID, "content": memory.content})
        return {"ok": True, "id": memory_id}

    @app.get("/api/tickets/{key}/access")
    async def ticket_access(key: str) -> list[dict[str, Any]]:
        ticket = await office.tickets.get(key)
        return [{"grant": g.model_dump(), "resource": r.model_dump()} for g, r in await office.access.active(ticket.id)]

    @app.post("/api/grants/{grant_id}/revoke")
    async def revoke_grant(grant_id: str) -> dict[str, Any]:
        await office.access.revoke(grant_id, by=LOCAL_OWNER_ID)
        return {"ok": True}

    @app.get("/api/tickets/{key}/rules")
    async def ticket_rules(key: str) -> dict[str, Any]:
        """Rules in effect for the ticket's current stage."""
        ticket = await office.tickets.get(key)
        project = await office.projects.get(ticket.project_id) if ticket.project_id else None
        compiled = await rules.compile(ticket=ticket, project=project, stage=ticket.stage or "any")
        return compiled.model_dump()


# ---- setup from the web (projects, connections, AI model) ----------------------------------------------


class SetupProject(BaseModel):
    id: str | None = None
    name: str
    path: str = ""
    team_id: str | None = None
    repo_url: str | None = None  # slug or link of the repository; with a connection it is saved as the canonical slug
    code_connection: str | None = None  # id of the code-host connection; "" unbinds, None leaves it
    main_branch: str = ""  # empty: leave it
    ci_tickets: bool | None = None  # "Tạo ticket khi CI nhánh chính đỏ" (AO-39); None: leave it
    test: str = ""
    build: str = ""
    lint: str = ""
    # Company network / slow builds. None = leave what the profile has; empty = remove it.
    setup: str | None = None  # run before the build (check repo:setup), e.g. "npm ci"
    timeouts: dict[str, int] | None = None  # seconds per command: {"test": 1800}
    env: dict[str, str] | None = None  # the build's own variables, never a secret
    test_glob: list[str] | None = None  # which files are tests (checks tests_changed, coverage)
    on_edit: str | None = None  # one command run after each file the AI edits, "{file}" = the path; its errors go back to the AI
    on_edit_files: list[str] | None = None  # globs of the files on_edit is run for; empty = every file
    # UI evidence (SI-23): how the office runs the app for screenshots; all empty = no UI profile
    ui_seed: str = ""
    ui_start: str = ""
    ui_url: str = ""
    ui_paths: str = ""  # globs, separated by commas, spaces or new lines


class TelegramBody(BaseModel):
    token: str


class ClaudeTokenBody(BaseModel):
    token: str


class ClaudeApiKeyBody(BaseModel):
    api_key: str


class PermissionsBody(BaseModel):
    mode: str | None = None
    allow_rules: list[str] | None = None


class OneAtATimeBody(BaseModel):
    enabled: bool


class TestsBody(BaseModel):
    """The office's test checks. A field left out keeps its value."""

    scope: str | None = None  # "changed" | "all"
    tests_catch_change: bool | None = None
    flaky_rerun: bool | None = None
    merge_test: bool | None = None  # the test run on the merge result
    merge_gate: bool | None = None  # the short run on the merge result when merge_test is off (AO-50)
    merge_gate_tests: list[str] | None = None  # its test files, from the repo root
    merge_gate_cap_s: float | None = None  # seconds past which it warns
    round_limit: int | None = None  # failed stage_complete rounds before a person is called; 0 = no limit


class TicketChecksBody(BaseModel):
    """One ticket's own choices; None = follow the office settings."""

    test_scope: str | None = None
    repo_test: bool | None = None  # the check "repo:test"
    tests_catch_change: bool | None = None
    flaky_rerun: bool | None = None
    merge_test: bool | None = None
    merge_gate: bool | None = None
    round_limit: int | None = None
    cost_cap_usd: float | None = None  # this ticket's own cost cap (0 = no cap); None = the office's cap


class BudgetBody(BaseModel):
    """The office's cost caps in USD; 0 = no cap. A field left out keeps its value."""

    ticket_usd: float | None = None
    stage_usd: float | None = None


def _tests_setup(settings: Any) -> dict[str, Any]:
    from minions.services.test_scope import OPTIONAL

    return {
        "scope": settings.test_scope,
        **{check: check not in settings.checks_off for check in OPTIONAL},
        "merge_gate_tests": settings.merge_gate_tests,
        "merge_gate_cap_s": settings.merge_gate_cap_s,
        "round_limit": settings.check_round_limit,
    }


def _check_round_limit(value: int | None) -> None:
    if value is not None and value < 0:
        raise HTTPException(422, "round_limit: số nguyên ≥ 0 (0 = không giới hạn)")


class AiBody(BaseModel):
    model: str
    effort: str | None = None  # "" = the model's default


class LearnBody(BaseModel):
    model: str  # the model of the run after a ticket is done (AO-78)


class StageModelsBody(BaseModel):
    stage_models: dict[str, str]  # stage → model; only the stages sent change


def _argv(text: str) -> list[str] | list[list[str]] | None:
    """The commands of a form field, one per line, quotes respected: one line → an argv list (as before), several
    → a list of argv lists (run in order). None when empty; 422 for a quote that is never closed."""
    from minions.domain.work import split_command

    try:
        commands = [argv for argv in (split_command(line) for line in text.splitlines() if line.strip()) if argv]
    except ValueError as exc:
        raise HTTPException(422, f"Lệnh có dấu nháy chưa đóng: {text.strip()[:120]}") from exc
    if not commands:
        return None
    return commands[0] if len(commands) == 1 else commands


def _cmd(profile: dict[str, Any], key: str) -> str:
    """profile[key] as the form shows it: one command per line."""
    import shlex

    value = profile.get(key)
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return shlex.join(value)
    if isinstance(value, list):
        return "\n".join(shlex.join([str(a) for a in v]) if isinstance(v, list) else str(v) for v in value if v)
    return ""


def _plain_cmd(profile: dict[str, Any], key: str) -> str:
    """Like _cmd, but quotes only arguments that need it: "{port}" stays readable in the form."""
    import shlex

    value = profile.get(key)
    if not (isinstance(value, list) and value and all(isinstance(v, str) for v in value)):
        return ""
    return " ".join(v if v and not re.search(r"[\s'\"\\]", v) else shlex.quote(v) for v in value)


def _ui_fields(profile: dict[str, Any]) -> dict[str, str]:
    ui = profile.get("ui") if isinstance(profile.get("ui"), dict) else {}
    return {
        "ui_seed": _plain_cmd(ui, "seed"),
        "ui_start": _plain_cmd(ui, "start"),
        "ui_url": str(ui.get("url") or ""),
        "ui_paths": ", ".join(str(p) for p in ui.get("paths") or []),
    }


def _ui_profile(body: SetupProject) -> dict[str, Any] | None:
    """profile["ui"] from the form: None when every UI field is empty; 422 when start or url is missing."""
    seed, start = _argv(body.ui_seed), _argv(body.ui_start)
    url = body.ui_url.strip()
    paths = [p for p in re.split(r"[\s,]+", body.ui_paths) if p]
    if not (seed or start or url or paths):
        return None
    if not start or not url:
        raise HTTPException(422, "Cấu hình giao diện cần cả lệnh start và URL")
    ui: dict[str, Any] = {"start": start, "url": url, "paths": paths}
    if seed:
        ui["seed"] = seed
    return ui


def _build_settings(body: SetupProject) -> dict[str, Any]:
    """The profile keys of the form's build settings that were sent (setup, timeouts, env, test_glob), checked;
    an empty value means "remove the key". 422 for a variable name that looks like a secret or a bad timeout."""
    from minions.services.checks import check_profile

    sent: dict[str, Any] = {}
    if body.setup is not None:
        sent["setup"] = _argv(body.setup)
    if body.timeouts is not None:
        sent["timeouts"] = {k.strip(): v for k, v in body.timeouts.items() if k.strip()}
    if body.env is not None:
        sent["env"] = {k.strip(): v for k, v in body.env.items() if k.strip()}
    if body.test_glob is not None:
        sent["test_glob"] = [g.strip() for g in body.test_glob if g.strip()]
    if body.on_edit is not None:
        command = _argv(body.on_edit)
        if command and not isinstance(command[0], str):
            raise HTTPException(422, "Lệnh sau mỗi lần sửa file chỉ nhận một lệnh (một dòng)")
        sent["on_edit"] = command
    if body.on_edit_files is not None:
        sent["on_edit_files"] = [g.strip() for g in body.on_edit_files if g.strip()]
    check_profile({k: v for k, v in sent.items() if v})
    return sent


def _telegram_env_key() -> str | None:
    import os

    from minions.channels.telegram import ENV_KEYS

    return next((k for k in ENV_KEYS if os.environ.get(k, "").strip()), None)


async def _bot_name(office: Office) -> str | None:
    if office.telegram is None:
        return None
    return office.telegram.bot_name or getattr(office.telegram.api, "bot_id", None)


SETUP_TRANSPORT: Any = None  # tests plug an httpx.MockTransport here to fake Telegram


def register_setup(app: FastAPI, office: Office) -> None:
    from minions.domain.work import ProjectAccess

    @app.get("/api/setup")
    async def setup() -> dict[str, Any]:
        from minions.channels.telegram import load_token

        # the outside systems in use, from the connections (Cài đặt › Kết nối); never a config value or a secret
        integrations = [
            {
                "name": a["name"],
                "title": a["title"],
                "capabilities": a["capabilities"],
                "connections": [
                    {"id": c["id"], "scope": c["scope"], "enabled": c["enabled"], "write": c["write"], "state": c["health"].get("state"), "identity": c["health"].get("identity")}
                    for c in a["connections"]
                ],
            }
            for a in await office.connections.overview()
            if a["connections"]
        ]
        projects = [p for p in await office.projects.list() if not p.is_default]
        return {
            "ai": {
                "name": office.settings.ai_name, "model": office.settings.ai_model or office.settings.default_model,
                "effort": office.settings.ai_effort or "", "efforts": list(EFFORTS), "kiro": KiroAcpRuntime.options(),
                "learn_model": office.settings.learn_model,
                "stage_models": office.settings.stage_models,
            },
            "tests": _tests_setup(office.settings),
            "budget": {"ticket_usd": office.settings.cost_cap_ticket_usd, "stage_usd": office.settings.cost_cap_stage_usd},
            "projects": [
                {
                    **p.model_dump(), "test": _cmd(p.profile, "test"), "build": _cmd(p.profile, "build"), "lint": _cmd(p.profile, "lint"), "setup": _cmd(p.profile, "setup"),
                    "on_edit": _plain_cmd(p.profile, "on_edit"), "on_edit_files": p.profile.get("on_edit_files") or [], **_ui_fields(p.profile),
                }
                for p in projects
            ],
            # team settings without any secret value: an old MCP entry may hold a token inline
            "teams": [
                {**(view := t.model_dump()), "settings": {**view["settings"], "mcp_servers": {s["name"]: s for s in office.mcp_servers.list(t)}}}
                for t in await office.teams.list_teams()
            ],
            "connections": {
                "telegram": {
                    "configured": bool(load_token(office.settings)),
                    "running": office.telegram is not None,
                    "bound": bool(office.telegram and office.telegram.chat_id),
                    "bot": await _bot_name(office),
                    "env_override": _telegram_env_key(),
                },
                # only whether a token is saved: its value never leaves <data>/secrets (AO-98 R-1)
                "claude_token": {"configured": office.claude_login.token() is not None},
                "claude_api_key": {"configured": office.claude_login.api_key() is not None},  # AO-101 R-4: same as the token
            },
            "integrations": integrations,
        }

    @app.get("/api/setup/toolchain")
    async def setup_toolchain(path: str) -> dict[str, Any]:
        """The languages a repo folder is in and the commands their toolchain packs propose (domain/toolchains.py);
        only the names of the files at its root are read."""
        folder = Path(path.strip()).expanduser()
        return toolchains.suggest(folder) if path.strip() and folder.is_dir() else {"toolchains": [], "commands": {}}

    @app.post("/api/setup/project")
    async def setup_project(body: SetupProject) -> dict[str, Any]:
        ui = _ui_profile(body)  # checked before anything is saved
        build_settings = _build_settings(body)  # the same: a secret-looking variable name is refused here
        if body.id:
            current = await office.projects.get(body.id)
            access = current.access if (current.path or "") == body.path else ProjectAccess.WORKTREE if body.path.strip() else ProjectAccess.READ_ONLY
            project = await office.projects.update(body.id, name=body.name, path=body.path, access=access, description=current.description)
        else:
            # no folder: a repository on a code host only, read through its connection
            project = await office.projects.create(body.name, path=body.path, access=ProjectAccess.WORKTREE if body.path.strip() else ProjectAccess.READ_ONLY)
        profile = dict(project.profile)
        for key in ("test", "build", "lint"):
            value = _argv(getattr(body, key))
            if value:
                profile[key] = value
            else:
                profile.pop(key, None)
        if ui:
            profile["ui"] = ui
        else:
            profile.pop("ui", None)
        for key, value in build_settings.items():
            if value:
                profile[key] = value
            else:
                profile.pop(key, None)
        warnings: list[str] = []
        try:
            project = await office.projects.configure(
                project.id, team_id=body.team_id or None, repo=body.repo_url or None, profile=profile, code_connection=body.code_connection,
                main_branch=body.main_branch or None, ci_tickets=body.ci_tickets, warnings=warnings,
            )  # fmt: skip
        except OfficeError:
            if not body.id:  # the repository was refused: a project created by this very request is taken back
                await office.db.execute("DELETE FROM projects WHERE id = ?", (project.id,))
            raise
        imported = await office.rules.import_conventions(project, by=LOCAL_OWNER_ID)
        return {"project": project.model_dump(), "imported_rules": [r.id for r in imported], "warnings": warnings}

    @app.post("/api/setup/telegram")
    async def setup_telegram(body: TelegramBody) -> dict[str, Any]:
        from minions.channels.telegram import TOKEN_RE, BotApi, TelegramError, token_path

        token = body.token.strip()
        if not TOKEN_RE.match(token):
            raise HTTPException(422, "Token không đúng dạng 123456789:AA… (lấy từ @BotFather)")
        import httpx

        api = BotApi(token, client=httpx.AsyncClient(transport=SETUP_TRANSPORT) if SETUP_TRANSPORT else None)
        try:
            me = await api.call("getMe")
        except TelegramError as exc:
            raise HTTPException(422, f"Telegram từ chối token: {exc}") from exc
        finally:
            await api.close()
        path = token_path(office.settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token, encoding="utf-8")
        running = office.telegram is not None and getattr(office.telegram.api, "bot_id", None) == token.split(":", 1)[0]
        if not running and SETUP_TRANSPORT is None:
            await office.stop_telegram()  # another bot was running: switch now
            await office.start_telegram(token)
        bound = bool(office.telegram and office.telegram.chat_id)
        env = _telegram_env_key()
        return {
            "ok": True,
            "bot": me.get("username"),
            "bound": bound,
            "next": "Bot đã vào group cũ và tiếp tục dùng các topic." if bound
            else "Tạo group Telegram (hoặc dùng group cũ), bật Topics, thêm bot làm admin rồi nhắn /start trong group.",
            "warning": f"Biến môi trường {env} đang đặt token khác: lần khởi động sau token đó sẽ được dùng. Hãy xoá biến này." if env else None,
        }

    @app.post("/api/setup/telegram/unbind")
    async def setup_telegram_unbind() -> dict[str, Any]:
        """Move the bot to another group: it leaves a notice in the current one, then waits for /start."""
        if office.telegram is None:
            raise HTTPException(409, "Telegram chưa chạy")
        if office.telegram.chat_id is None:
            raise HTTPException(409, "Bot chưa gắn group nào")
        await office.telegram.unbind()
        return {"ok": True, "next": "Nhắn /start trong group mới (đã bật Topics, bot là admin)."}

    @app.post("/api/setup/telegram/off")
    async def setup_telegram_off() -> dict[str, Any]:
        from minions.channels.telegram import token_path

        await office.stop_telegram()
        token_path(office.settings).unlink(missing_ok=True)
        return {"ok": True, "warning": f"Biến môi trường {_telegram_env_key()} vẫn còn token: lần khởi động sau bot sẽ chạy lại." if _telegram_env_key() else None}

    @app.post("/api/setup/claude-token")
    async def setup_claude_token(body: ClaudeTokenBody) -> dict[str, Any]:
        """The office signs Claude in with this token and a config folder of its own from the next run (AO-98)."""
        if not body.token.strip():
            raise HTTPException(422, "Dán token do `claude setup-token` in ra")
        office.claude_login.save(body.token)
        return {"ok": True, "configured": True}

    @app.post("/api/setup/claude-token/off")
    async def setup_claude_token_off() -> dict[str, Any]:
        """Back to the machine owner's own Claude sign-in from the next run."""
        office.claude_login.clear()
        return {"ok": True, "configured": False}

    @app.post("/api/setup/claude-api-key")
    async def setup_claude_api_key(body: ClaudeApiKeyBody) -> dict[str, Any]:
        """The office signs the Claude CLI in with this Anthropic API key from the next run; it wins over a token (AO-101)."""
        if not body.api_key.strip():
            raise HTTPException(422, "Dán API key Anthropic (sk-ant-api…)")
        office.claude_login.save_api_key(body.api_key)
        return {"ok": True, "configured": True}

    @app.post("/api/setup/claude-api-key/off")
    async def setup_claude_api_key_off() -> dict[str, Any]:
        """Back to the token, or the machine owner's own Claude sign-in, from the next run."""
        office.claude_login.clear_api_key()
        return {"ok": True, "configured": False}

    @app.get("/api/setup/clis")
    async def setup_clis(prefix: str | None = None) -> list[dict[str, Any]]:
        """Each coding-agent CLI on this machine (AO-101 AC-9): installed, signed in, with its install and sign-in
        commands; `prefix` checks one again (the card's "Kiểm tra")."""
        import asyncio

        from minions.domain.cli_agents import PROFILES
        from minions.services.preflight import Preflight

        if prefix is not None and prefix not in PROFILES:
            raise HTTPException(404, f"Không có CLI '{prefix}'")
        profiles = [PROFILES[prefix]] if prefix is not None else list(PROFILES.values())
        preflight = office.preflight or Preflight(office)
        states = await asyncio.gather(*(preflight.cli_state(p) for p in profiles))
        return [
            {"prefix": p.prefix, "name": p.name, "executable": p.executable, "install": p.install, "sign_in": p.sign_in, "gates_tools": p.gates_tools, "state": state}
            for p, state in zip(profiles, states, strict=True)
        ]

    @app.get("/api/model-catalog")
    async def model_catalog() -> dict[str, Any]:
        """Where the model catalog in use comes from (AO-101), with the ready-made providers and their suggested models."""
        return {**office.model_catalog.summary(), "templates": office.model_catalog.templates()}

    @app.post("/api/model-catalog/update")
    async def model_catalog_update() -> dict[str, Any]:
        """Download the catalog from models.dev now: the only time the office calls it (AO-101 CD-1)."""
        from minions.services.model_catalog import CatalogUpdateError

        try:
            summary = await office.model_catalog.update()
        except CatalogUpdateError as exc:
            raise HTTPException(502, f"Không cập nhật được danh mục: {exc}. Danh mục đang dùng được giữ nguyên.") from exc
        await office.audit.record("model_catalog:update", "updated", detail={"providers": summary["providers"], "models": summary["models"]})
        office.bus.publish("connections.changed", id="model-catalog")
        return summary

    @app.post("/api/projects/{project_id}/permissions")
    async def project_permissions(project_id: str, body: PermissionsBody) -> dict[str, Any]:
        """The project's permission mode and its "always allow" rules (removing a rule asks again next time)."""
        before = await office.projects.get(project_id)
        project = await office.projects.set_permissions(project_id, mode=body.mode, allow_rules=body.allow_rules)
        await office.audit.record(
            "permission:project", "changed", target=project.name,
            detail={"from": {"mode": before.permission_mode, "rules": before.allow_rules}, "to": body.model_dump(exclude_none=True)},
        )
        # pending cards the new permission allows are approved by themselves (a narrower one approves nothing)
        return {**project.model_dump(), "auto_approved": await office.permissions_recheck(project_id=project.id)}

    @app.post("/api/projects/{project_id}/one-at-a-time")
    async def project_one_at_a_time(project_id: str, body: OneAtATimeBody) -> dict[str, Any]:
        """The project's "Chạy từng ticket một" switch (SI-31). Off releases every ticket waiting only for its turn;
        on leaves the running tickets alone: only tickets started afterwards wait."""
        before = await office.projects.get(project_id)
        project = await office.projects.set_one_at_a_time(project_id, body.enabled)
        released = 0 if project.runs_one_at_a_time else await office.tickets.release_queue(project.id)
        await office.audit.record(
            "project:one_at_a_time", "changed", target=project.name,
            detail={"from": before.runs_one_at_a_time, "to": project.runs_one_at_a_time, "released": released},
        )
        if released:
            office.scheduler.kick()
        return {**project.model_dump(), "released": released}

    @app.post("/api/setup/ai")
    async def setup_ai(body: AiBody) -> dict[str, Any]:
        import yaml

        model = body.model.strip()
        if not model:
            raise HTTPException(422, "Chọn model")
        effort = (body.effort or "").strip() or None
        if effort and effort not in EFFORTS:
            raise HTTPException(422, f"Effort: {', '.join(EFFORTS)}")
        office.settings.ai_model, office.settings.ai_effort = model, effort
        path = office.settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["ai_model"], data["ai_effort"] = model, effort
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return {"ok": True, "model": model, "effort": effort}

    @app.post("/api/setup/learn")
    async def setup_learn(body: LearnBody) -> dict[str, Any]:
        import yaml

        model = body.model.strip()
        if not model:
            raise HTTPException(422, "Chọn model")
        office.settings.learn_model = model
        path = office.settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["learn_model"] = model
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        return {"ok": True, "model": model}

    @app.post("/api/setup/stage-models")
    async def setup_stage_models(body: StageModelsBody) -> dict[str, Any]:
        """The office's model of some stages (AO-77 BR-1); "" = the stage follows the team and Settings › AI."""
        import yaml

        stage_models = {**office.settings.stage_models, **{stage.strip(): model.strip() for stage, model in body.stage_models.items()}}
        if "" in stage_models:
            raise HTTPException(422, "Thiếu tên stage")
        before = office.settings.stage_models
        office.settings.stage_models = stage_models
        path = office.settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["stage_models"] = stage_models
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        await office.audit.record("setup:stage_models", "changed", target="office", detail={"from": before, "to": stage_models})
        return {"ok": True, "stage_models": stage_models}

    @app.post("/api/setup/tests")
    async def setup_tests(body: TestsBody) -> dict[str, Any]:
        """What the office's test checks run: the tests a change needs ("changed") or the whole suite ("all")."""
        import yaml

        from minions.services.test_scope import OPTIONAL, SCOPES

        if body.scope is not None and body.scope not in SCOPES:
            raise HTTPException(422, f"scope: {', '.join(SCOPES)}")
        _check_round_limit(body.round_limit)
        if body.merge_gate_cap_s is not None and body.merge_gate_cap_s < 0:
            raise HTTPException(422, "merge_gate_cap_s: số giây ≥ 0 (0 = không cảnh báo)")
        settings = office.settings
        before = _tests_setup(settings)
        if body.scope is not None:
            settings.test_scope = body.scope
        if body.round_limit is not None:
            settings.check_round_limit = body.round_limit
        if body.merge_gate_tests is not None:
            settings.merge_gate_tests = [path.strip() for path in body.merge_gate_tests if path.strip()]
        if body.merge_gate_cap_s is not None:
            settings.merge_gate_cap_s = body.merge_gate_cap_s
        off = set(settings.checks_off)
        for check in OPTIONAL:
            on = getattr(body, check, None)
            if on is not None:
                off.discard(check) if on else off.add(check)
        settings.checks_off = sorted(off)
        path = settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["test_scope"], data["checks_off"] = settings.test_scope, settings.checks_off
        data["check_round_limit"] = settings.check_round_limit
        data["merge_gate_tests"], data["merge_gate_cap_s"] = settings.merge_gate_tests, settings.merge_gate_cap_s
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        after = _tests_setup(settings)
        await office.audit.record("setup:tests", "changed", target="office", detail={"from": before, "to": after})
        return {"ok": True, **after}

    @app.get("/api/metrics")
    async def metrics(project: str = "", days: float = 30) -> dict[str, Any]:
        """Outcome numbers of the stage-flow tickets (services/metrics.py): merges, cost, gates sent back, failing checks."""
        from minions.services.metrics import outcome, tracking, waits

        data = await outcome(office.db, project_id=project or None, days=days)
        data["waits"] = await waits(office.db, project_id=project or None, days=days)
        data["tracking"] = await tracking(office.db, project_id=project or None, days=days)
        data["projects"] = [{"id": p.id, "name": p.name} for p in await office.projects.list() if not p.is_default]
        return data

    @app.post("/api/setup/budget")
    async def setup_budget(body: BudgetBody) -> dict[str, Any]:
        """The cost caps of a ticket and of one stage attempt (services/budget.py)."""
        import yaml

        settings = office.settings
        before = {"ticket_usd": settings.cost_cap_ticket_usd, "stage_usd": settings.cost_cap_stage_usd}
        for field, name in (("ticket_usd", "cost_cap_ticket_usd"), ("stage_usd", "cost_cap_stage_usd")):
            value = getattr(body, field)
            if value is not None:
                if value < 0:
                    raise HTTPException(422, "Trần chi phí không được âm (0 = không giới hạn)")
                setattr(settings, name, value)
        path = settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["cost_cap_ticket_usd"], data["cost_cap_stage_usd"] = settings.cost_cap_ticket_usd, settings.cost_cap_stage_usd
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        after = {"ticket_usd": settings.cost_cap_ticket_usd, "stage_usd": settings.cost_cap_stage_usd}
        await office.audit.record("setup:budget", "changed", target="office", detail={"from": before, "to": after})
        return {"ok": True, **after}

    @app.post("/api/tickets/{key}/checks")
    async def ticket_checks(key: str, body: TicketChecksBody) -> dict[str, Any]:
        """This ticket's own test checks: which tests run (changed / all) and the optional checks, over the settings."""
        from minions.services.test_scope import SCOPES, clean_options, ticket_options

        if body.test_scope is not None and body.test_scope not in SCOPES:
            raise HTTPException(422, f"test_scope: {', '.join(SCOPES)}")
        _check_round_limit(body.round_limit)
        before = await office.tickets.get(key)
        chosen = body.model_dump()
        chosen["repo:test"] = chosen.pop("repo_test")
        ticket = await office.tickets.set_check_options(key, clean_options(chosen))
        await office.audit.record("ticket:checks", "changed", target=ticket.key, detail={"from": ticket_options(before), "to": ticket_options(ticket)})
        return {"ticket": ticket.model_dump(), "options": ticket_options(ticket), "office": _tests_setup(office.settings)}

    @app.post("/api/tickets/{key}/priority")
    async def ticket_priority(key: str, body: PriorityBody) -> dict[str, Any]:
        """The ticket's priority: a higher one runs first when a slot frees (AO-47); a run in progress is not cut."""
        before = await office.tickets.get(key)
        ticket = await office.tickets.set_priority(key, body.priority)
        await office.audit.record("ticket:priority", "changed", target=ticket.key, detail={"from": before.priority.value, "to": ticket.priority.value})
        office.scheduler.kick()
        return ticket.model_dump()

    @app.post("/api/tickets/{key}/models")
    async def ticket_model(key: str, body: ModelsBody) -> dict[str, Any]:
        """The model and effort of this ticket or of one of its stages, over Settings › AI; from the next run on."""
        before = await office.tickets.get(key)
        stages = [s.id for s in (await office.stages.template_of(before)).stages] if before.stage_template else []
        choice = clean_choice(body.model, body.effort)
        await office.providers.check_tools(choice.get("model"))  # a model without tool calling cannot work a stage (AO-69 Q5)
        chosen = with_choice(ticket_models(before.models_json), body.stage or None, choice, stages)
        ticket = await office.tickets.set_models(key, chosen)
        await office.audit.record("ticket:models", "changed", target=ticket.key, detail={"from": ticket_models(before.models_json), "to": chosen})
        return ticket.model_dump()

    @app.post("/api/setup/ai/kiro-models")
    async def kiro_models() -> dict[str, Any]:
        """Ask Kiro CLI which models this account may use (`kiro-cli chat --list-models --format json`). What a Kiro
        session advertised is kept as well; the settings page offers both."""
        found = await list_kiro_models(office.settings.kiro_cli_path)
        if found:
            kiro_acp.ADVERTISED["models"] = found
        return KiroAcpRuntime.options()


async def list_kiro_models(cli_path: str | None) -> list[dict[str, str]]:
    """The models `kiro-cli chat --list-models` names: [{"value", "name"}]. The JSON shape is not documented, so any list
    of strings or of objects with an id is taken; plain text falls back to one model id per line."""
    import asyncio
    import json as _json

    exe = cli_path or kiro_acp.find_kiro_cli()
    if not exe:
        raise HTTPException(409, "Không tìm thấy kiro-cli trên máy chạy office (đặt kiro_cli_path trong config.yaml).")
    try:
        proc = await asyncio.create_subprocess_exec(exe, "chat", "--list-models", "--format", "json", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), 60)
    except (OSError, TimeoutError) as exc:
        raise HTTPException(502, f"kiro-cli không trả lời: {exc}") from exc
    text = out.decode("utf-8", "replace").strip()
    if proc.returncode != 0 and not text:
        raise HTTPException(502, f"kiro-cli lỗi: {kiro_acp.stderr_summary(err.decode('utf-8', 'replace'))[:400]}")
    try:
        data: Any = _json.loads(text)
    except ValueError:
        data = [line.strip().split()[0] for line in text.splitlines() if line.strip() and not line.strip().startswith(("#", "-", "*"))]
    if isinstance(data, dict):
        data = next((v for k, v in data.items() if isinstance(v, list) and "model" in k.lower()), next((v for v in data.values() if isinstance(v, list)), []))
    found: list[dict[str, str]] = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, str):
            found.append({"value": entry, "name": entry})
        elif isinstance(entry, dict):
            value = next((entry[k] for k in ("model_id", "modelId", "id", "model", "name") if entry.get(k)), None)
            if value:
                found.append({"value": str(value), "name": str(entry.get("name") or entry.get("model_name") or value)})
    return found
