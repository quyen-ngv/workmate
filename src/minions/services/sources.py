"""Sources of a ticket (SI-39): the tickets, Jira issues, repo files and URLs its description names, which of them
the AI read (from the run activity, never from what the AI says), skipped with a reason, or could not read.

The list is written when the ticket is created and when its description changes (`sync_tx`, one place for every
way a ticket is made). "external" (a URL outside the configured Jira/Confluence) and "out_of_scope" (another team's
ticket or Jira project) are not stored: they depend on the ticket's team, set only when its workflow starts.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from minions.domain.errors import NotFound, OfficeError, PolicyDenied
from minions.domain.ids import utcnow
from minions.domain.sources import STATUS_LABEL, display, parse_refs
from minions.domain.stage import StageDef
from minions.domain.work import Comment, Ticket
from minions.services.skills import _git
from minions.store import Tx
from minions.tools.registry import tool_def

if TYPE_CHECKING:
    from minions.app import Office

FILE_LIMIT = 512 * 1024
HEADING_BYTES = 4096
ERROR_LIMIT = 300
COMMENT_POSITION = 100_000  # people's comments come after the description's sources
FILE_READ_TOOLS = {"Read", "NotebookRead"}
DOC_READ_TOOL = "doc_get"  # what opens a document of a ticket: the basis of a pack stage is read with it
TOKEN_SPLIT = re.compile(r"[\s'\"<>|;&()]+")
# A shell command that prints a file's content (R4). Only one plain command counts: a chain, pipe, redirection or
# substitution (`cat a; git add x`, `cat x > y`, `$(…)`) is not taken apart, so it never marks a file read.
FILE_READ_COMMAND = re.compile(r"^\s*(?:cat|head|tail|less|more|nl|bat|type|sed\s+-n|Get-Content|gc)\s", re.IGNORECASE)
NOT_ONE_COMMAND = re.compile(r"[;&|\n\r>`]|\$\(")


async def sync_tx(tx: Tx, ticket_id: int, description: str) -> None:
    """Split the description into sources inside the caller's transaction. Sources kept keep their status, new ones
    are unread, the ones gone are hidden (kept for history). A key is a source only when a ticket with that key
    exists or its prefix is the Jira project key of a team."""
    row = await tx.fetchone("SELECT key FROM tickets WHERE id = ?", (ticket_id,))
    own = str(row["key"]).upper() if row else ""
    jira = {
        str(r["k"]).upper()
        for r in await tx.fetchall("SELECT jira_project_key AS k FROM teams WHERE jira_project_key IS NOT NULL AND jira_project_key <> ''")
    }
    wanted: list[tuple[str, str, str]] = []
    for raw in parse_refs(description):
        kind, ref = raw.kind, raw.ref
        if kind == "code":
            if ref.upper() == own:
                continue
            hit = await tx.fetchone("SELECT key FROM tickets WHERE key = ? COLLATE NOCASE", (ref,))
            if hit:
                kind, ref = "ticket", str(hit["key"])
            elif ref.split("-", 1)[0].upper() in jira:
                kind, ref = "jira", ref.upper()
            else:
                continue  # R-12, ISO-8601, AC-1, a key with no ticket…: not a source
        if (kind, ref, raw.locator) not in wanted:
            wanted.append((kind, ref, raw.locator))
    now = utcnow()
    for position, (kind, ref, locator) in enumerate(wanted):
        await tx.execute(
            "INSERT INTO ticket_sources(ticket_id, kind, ref, locator, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(ticket_id, kind, ref, locator) DO UPDATE SET position = excluded.position, active = 1, updated_at = excluded.updated_at",
            (ticket_id, kind, ref, locator, position, now, now),
        )
    for old in await tx.fetchall("SELECT id, kind, ref, locator FROM ticket_sources WHERE ticket_id = ? AND kind <> 'comment' AND active = 1", (ticket_id,)):
        if (old["kind"], old["ref"], old["locator"]) not in wanted:
            await tx.execute("UPDATE ticket_sources SET active = 0, updated_at = ? WHERE id = ?", (now, old["id"]))
    await tx.execute("UPDATE tickets SET sources_at = ? WHERE id = ?", (now, ticket_id))


class SourceService:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def sync(self, ticket_id: int) -> None:
        async with self.office.db.tx() as tx:
            row = await tx.fetchone("SELECT description FROM tickets WHERE id = ?", (ticket_id,))
            if row is not None:
                await sync_tx(tx, ticket_id, str(row["description"] or ""))

    async def ensure(self, ticket: Ticket) -> None:
        """A ticket created before sources existed gets its list on first need (its next run, the check, the web)."""
        row = await self.office.db.fetchone("SELECT sources_at FROM tickets WHERE id = ?", (ticket.id,))
        if row is not None and row["sources_at"] is None:
            await self.sync(ticket.id)

    async def add_comments(self, ticket_id: int, comments: list[Comment]) -> None:
        """People's comments the first run received in its prompt: sources already read."""
        now = utcnow()
        async with self.office.db.tx() as tx:
            for c in comments:
                await tx.execute(
                    "INSERT INTO ticket_sources(ticket_id, kind, ref, locator, position, status, done_at, created_at, updated_at) "
                    "VALUES (?, 'comment', ?, '', ?, 'read', ?, ?, ?) ON CONFLICT(ticket_id, kind, ref, locator) DO NOTHING",
                    (ticket_id, f"comment:{c.id}", COMMENT_POSITION + c.id, now, now, now),
                )

    # ---- read from the activity --------------------------------------------------------------------------

    async def refresh(self, ticket: Ticket) -> None:
        """Mark sources read (or not readable) from the finished read activities of every run of the ticket."""
        await self.ensure(ticket)
        office = self.office
        rows = await office.db.fetchall(
            "SELECT id, kind, ref, status FROM ticket_sources WHERE ticket_id = ? AND active = 1 AND kind IN ('ticket', 'jira', 'file', 'url') "
            "AND status IN ('unread', 'error')",
            (ticket.id,),
        )
        if not rows:
            return
        events = await office.db.fetchall(
            "SELECT e.activity_json FROM run_events e JOIN runs r ON r.id = e.run_id WHERE r.ticket_id = ? "
            "AND json_extract(e.activity_json, '$.kind') IN ('read', 'command', 'office') "
            "AND json_extract(e.activity_json, '$.status') IN ('ok', 'error') ORDER BY e.id",
            (ticket.id,),
        )
        acts = [json.loads(e["activity_json"]) for e in events]
        roots = await self.roots(ticket)
        now = utcnow()
        for row in rows:
            ok, error = False, None
            for act in acts:
                if not _matches(row["kind"], row["ref"], act.get("fields") or {}):
                    continue
                if act.get("status") == "ok":
                    ok = True
                    break
                error = str((act.get("fields") or {}).get("error") or act.get("title") or "lỗi")[:ERROR_LIMIT]
            if ok:
                await office.db.execute(
                    "UPDATE ticket_sources SET status = 'read', error = NULL, done_at = ?, updated_at = ? WHERE id = ?", (now, now, row["id"])
                )
            elif error is not None and row["kind"] == "file" and _exists(roots, row["ref"]):
                # a failed read of the wrong path: the file is there, so it is still unread (R6)
                if row["status"] == "error":
                    await office.db.execute(
                        "UPDATE ticket_sources SET status = 'unread', error = NULL, done_at = NULL, updated_at = ? WHERE id = ?", (now, row["id"])
                    )
            elif error is not None and (row["status"] != "error"):
                await office.db.execute(
                    "UPDATE ticket_sources SET status = 'error', error = ?, done_at = ?, updated_at = ? WHERE id = ?", (error, now, now, row["id"])
                )

    async def skip(self, ticket: Ticket, ref: str, reason: str) -> list[str]:
        """The AI says a source does not bear on the ticket. It can never mark a source read. Returns what was skipped."""
        reason = (reason or "").strip()
        if not reason:
            raise OfficeError("reason is required: say why this source does not bear on the ticket")
        await self.ensure(ticket)
        rows = await self.office.db.fetchall(
            "SELECT id, kind, ref, locator, status FROM ticket_sources WHERE ticket_id = ? AND active = 1 AND kind <> 'comment' ORDER BY position",
            (ticket.id,),
        )
        wanted = (ref or "").strip()
        exact = [r for r in rows if display(r["kind"], r["ref"], r["locator"]) == wanted]
        hits = exact or [r for r in rows if r["ref"].lower() == wanted.lower()]
        if not hits:
            valid = ", ".join(display(r["kind"], r["ref"], r["locator"]) for r in rows) or "(none)"
            raise NotFound(f"'{wanted}' is not a source of {ticket.key}. Sources: {valid}")
        now = utcnow()
        done = []
        for r in hits:
            if r["status"] == "read":
                continue
            await self.office.db.execute(
                "UPDATE ticket_sources SET status = 'skipped', reason = ?, done_at = ?, updated_at = ? WHERE id = ?", (reason[:500], now, now, r["id"])
            )
            done.append(display(r["kind"], r["ref"], r["locator"]))
        return done

    # ---- what people and the prompt see ------------------------------------------------------------------

    async def list(self, ticket: Ticket, *, refresh: bool = True) -> list[dict[str, Any]]:
        """Every active source with its shown status. Another team's ticket shows its key only: no title anywhere."""
        if refresh:
            await self.refresh(ticket)
        else:
            await self.ensure(ticket)
        office = self.office
        rows = await office.db.fetchall(
            "SELECT * FROM ticket_sources WHERE ticket_id = ? AND active = 1 ORDER BY position, id", (ticket.id,)
        )
        jira_teams = {
            str(r["k"]).upper(): r["id"]
            for r in await office.db.fetchall("SELECT id, jira_project_key AS k FROM teams WHERE jira_project_key IS NOT NULL AND jira_project_key <> ''")
        }
        hosts = await self._atlassian_hosts()
        # a path the description names that is no file of the repo (`services/test_scope.select`, a function) cannot be read
        lookup = any(r["kind"] == "file" and r["status"] == "unread" for r in rows)
        tracked = await self._project_files(ticket) if lookup else None
        roots = await self.roots(ticket) if lookup and tracked is None else []
        out = []
        for r in rows:
            kind, ref = r["kind"], r["ref"]
            item: dict[str, Any] = {
                "kind": kind,
                "ref": ref,
                "locator": r["locator"],
                "display": display(kind, ref, r["locator"]),
                "status": r["status"],
                "reason": r["reason"],
                "error": r["error"],
                "required": True,
                "title": None,
                "link": None,
            }
            if kind == "ticket":
                other = await office.db.fetchone("SELECT key, title, team_id FROM tickets WHERE key = ?", (ref,))
                if other is None or (other["team_id"] is not None and other["team_id"] != ticket.team_id):
                    item.update(required=False, status="out_of_scope")
                else:
                    item.update(title=other["title"], link=other["key"])
            elif kind == "jira":
                if jira_teams.get(ref.split("-", 1)[0]) != ticket.team_id:
                    item.update(required=False, status="out_of_scope")
            elif kind == "url":
                if (urlparse(ref).hostname or "").lower() not in hosts and not await office.sourcehub.recognize(ticket, ref):
                    item.update(required=False, status="external", link=ref)
                else:
                    item["link"] = ref
            elif kind == "file":
                item["link"] = ref
                if r["status"] == "unread" and _missing(ref, tracked, roots):
                    item.update(required=False, status="missing")
            elif kind == "comment":
                comment = await office.db.fetchone("SELECT author_id, body, created_at FROM comments WHERE id = ? AND ticket_id = ?", (int(ref.split(":", 1)[1]), ticket.id))
                if comment is not None:
                    item["title"] = f"{comment['author_id'] or 'người'} · {str(comment['created_at'])[:16].replace('T', ' ')}: {_one_line(comment['body'], 120)}"
            item["label"] = STATUS_LABEL.get(item["status"], item["status"])
            out.append(item)
        return out

    async def unread_required(self, ticket: Ticket) -> list[str]:
        return [s["display"] for s in await self.list(ticket) if s["required"] and s["status"] == "unread"]

    # ---- one stage attempt -------------------------------------------------------------------------------

    async def stage_calls(self, stage_run_id: int) -> list[dict[str, Any]]:
        """The fields of every finished tool call of the AI's own runs of one stage attempt, oldest first (the
        reviewers' runs of that attempt are not the author's reading)."""
        rows = await self.office.db.fetchall(
            "SELECT e.activity_json FROM run_events e JOIN runs r ON r.id = e.run_id WHERE r.stage_run_id = ? AND r.purpose IS NULL "
            "AND json_extract(e.activity_json, '$.status') = 'ok' ORDER BY e.id",
            (stage_run_id,),
        )
        return [json.loads(r["activity_json"]).get("fields") or {} for r in rows]

    async def basis(self, ticket: Ticket, stage: StageDef, stage_run_id: int) -> list[dict[str, Any]]:
        """The documents a stage of a pack flow is written from, in the shape of `list()`: what the pack says its
        outputs are based on (the ticket's own document first, else its parent's), and for a task the document of the
        parent it was created from (the breakdown). None of them is stored as a source of the ticket: they follow from
        the pack. One is read when the AI opened it with doc_get in a run of this stage attempt, or when the office
        put all of it in the stage prompt."""
        office = self.office
        if not office.docs.applies(ticket):
            return []
        pack = office.docs.pack_of(ticket)
        outputs = {o for out in stage.outputs for o in out.split("|")}
        wanted = [base for out in sorted(outputs) if out in pack.doc_types for base in pack.doc_types[out].based_on if base not in outputs]
        if not wanted:
            return []
        parent = await office.tickets.get(ticket.parent_id) if ticket.parent_id is not None else None
        owners = [ticket] + ([parent] if parent is not None else [])
        found: list[tuple[Ticket, Any]] = []
        for name in dict.fromkeys(wanted):
            for owner in owners:
                doc = await office.tickets.get_document(owner.id, name)
                if doc is not None:
                    found.append((owner, doc))
                    break
        if parent is not None:
            for name in [o for s in pack.flows.get(parent.stage_template or "", []) if s.spawn is not None for o in s.outputs]:
                doc = await office.tickets.get_document(parent.id, name)
                if doc is not None and (parent.id, name) not in {(o.id, d.key) for o, d in found}:
                    found.append((parent, doc))
        calls = [c for c in await self.stage_calls(stage_run_id) if c.get("tool") == DOC_READ_TOOL]
        given = await office.doccontext.inlined(ticket, stage)
        out = []
        for owner, doc in found:
            opened = any(str(c.get("key") or "") == doc.key and str(c.get("ticket") or ticket.key).upper() == owner.key.upper() for c in calls)
            in_prompt = (owner.id, doc.key) in given
            how = f'doc_get(key="{doc.key}")' if owner.id == ticket.id else f'doc_get(ticket="{owner.key}", key="{doc.key}")'
            status = "read" if opened or in_prompt else "unread"
            out.append({
                "kind": "doc", "ref": f"{owner.key}/{doc.key}", "locator": "", "display": f"{owner.key}/{doc.key} [{how}]", "status": status,
                "reason": "văn phòng đã đưa toàn bộ vào prompt" if in_prompt and not opened else None, "error": None, "required": True,
                "title": None, "link": None, "label": STATUS_LABEL[status],
            })  # fmt: skip
        return out

    async def search_text(self, ticket: Ticket) -> str:
        """Words that say what the sources are about, for finding similar work: the titles of this team's tickets,
        file names and the first heading of a markdown file, URLs. Another team's ticket adds nothing."""
        parts: list[str] = []
        roots = await self.roots(ticket)
        for s in await self.list(ticket, refresh=False):
            if s["status"] == "out_of_scope" or s["kind"] == "comment":
                continue
            if s["kind"] == "ticket" and s["title"]:
                parts.append(s["title"])
            elif s["kind"] == "file":
                parts.append(Path(s["ref"]).stem.replace("-", " ").replace("_", " "))
                if s["ref"].endswith(".md"):
                    heading = _heading(roots, s["ref"])
                    if heading:
                        parts.append(heading)
            elif s["kind"] == "url":
                parts.append(s["ref"])
        return " ".join(parts)

    async def roots(self, ticket: Ticket) -> list[Path]:
        """Where the ticket's files are: the workspace of its root ticket, then its project folder."""
        office = self.office
        root = await office.tickets.root_of(ticket.id)
        dirs = [office.settings.workspaces_dir / root.key]
        if ticket.project_id:
            try:
                project = await office.projects.get(ticket.project_id)
            except OfficeError:
                project = None
            if project is not None and project.path:
                dirs.append(Path(project.path))
        return [d.resolve() for d in dirs if d.is_dir()]

    async def _project_files(self, ticket: Ticket) -> list[str] | None:
        """The files tracked in the git repo of the ticket's project, None when it has no project repo. The project,
        not the workspace: a file the AI creates in its turn does not become a source it still has to read."""
        if not ticket.project_id:
            return None
        try:
            project = await self.office.projects.get(ticket.project_id)
        except OfficeError:
            return None
        if not project.path or not Path(project.path).is_dir():
            return None
        code, out = await _git(Path(project.path), "ls-files", "-z")
        return [f for f in out.split("\0") if f] if code == 0 else None

    async def file_text(self, ticket: Ticket, path: str) -> dict[str, Any]:
        """The content of a file that is a source of the ticket, from its workspace or project only."""
        wanted = path.replace("\\", "/").strip()
        row = await self.office.db.fetchone(
            "SELECT 1 FROM ticket_sources WHERE ticket_id = ? AND kind = 'file' AND active = 1 AND ref = ?", (ticket.id, wanted)
        )
        if row is None:
            raise PolicyDenied(f"{wanted} không phải nguồn của {ticket.key}")
        for root in await self.roots(ticket):
            target = (root / wanted).resolve()
            if not target.is_relative_to(root) or ".git" in target.relative_to(root).parts:
                raise PolicyDenied("đường dẫn nằm ngoài thư mục của ticket")
            if target.is_file():
                with target.open("rb") as fh:
                    data = fh.read(FILE_LIMIT + 1)
                return {"path": wanted, "text": data[:FILE_LIMIT].decode("utf-8", "replace"), "truncated": len(data) > FILE_LIMIT}
        raise NotFound(f"không tìm thấy {wanted} trong workspace hay thư mục dự án")

    async def _atlassian_hosts(self) -> set[str]:
        """Hosts of the Atlassian sites the office is connected to (the `site` of its Jira / Confluence connections)."""
        hosts = set()
        for spec in await self.office.connections.list():
            site = spec.config.get("site") if spec.enabled else None
            host = (urlparse(site if "://" in site else f"https://{site}").hostname or "").lower() if isinstance(site, str) and site else ""
            if host:
                hosts.add(host)
        return hosts


def _read(fields: dict[str, Any]) -> tuple[str, str]:
    """(kind, reference) of the document a recorded call read, as its tool says (`ToolDef.reads_source`): ("ticket",
    "AO-3"), ("jira", "PAY-120"), ("page", "12345"), ("file", "src/a.py"). ("", "") for a call that read no such document."""
    definition = tool_def(str(fields.get("tool") or ""))
    read = definition.reads_source(fields) if definition is not None and definition.reads_source is not None else None
    what, _, value = (read or "").partition(":")
    return what, value.strip()


def _matches(kind: str, ref: str, fields: dict[str, Any]) -> bool:
    tool = str(fields.get("tool") or "")
    if kind in ("ticket", "jira", "url"):
        what, value = _read(fields)
        if not value:
            return False
        if kind == "url":  # the URL of a wiki page holds its id, the URL of an issue its key
            if what == "page":
                return re.search(rf"(?<!\d){re.escape(value)}(?!\d)", ref) is not None
            return what == "jira" and re.search(rf"(?<![\w-]){re.escape(value.upper())}(?![\w-])", ref.upper()) is not None
        return what == kind and value.upper() == ref.upper()
    if kind == "file":
        paths: list[str] = []
        if tool in FILE_READ_TOOLS:
            paths.append(str(fields.get("path") or ""))
        what, value = _read(fields)  # an office tool that returns the file's content or its outline (code_read, code_outline)
        if what == "file":
            paths.append(value)
        command = str(fields.get("command") or "")
        if FILE_READ_COMMAND.match(command) and not NOT_ONE_COMMAND.search(command):  # not `ls` / `git add` / `rm`
            paths += TOKEN_SPLIT.split(command)
        return any(_same_file(p, ref) for p in paths if p)
    return False


def _same_file(path: str, ref: str) -> bool:
    p = path.replace("\\", "/").strip()
    return p == ref or p.endswith("/" + ref)


def _exists(roots: list[Path], ref: str) -> bool:
    for root in roots:
        target = (root / ref).resolve()
        if target.is_relative_to(root) and target.is_file():
            return True
    return False


def _missing(ref: str, tracked: list[str] | None, roots: list[Path]) -> bool:
    """A file source that is no file of the project repo (or, without one, of the ticket's folders). With nowhere to
    look it is not called missing: it stays a source to read."""
    if tracked is not None:
        return not any(_same_file(f, ref) for f in tracked)
    return bool(roots) and not _exists(roots, ref)


def _heading(roots: list[Path], ref: str) -> str:
    for root in roots:
        target = (root / ref).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        try:
            with target.open("rb") as fh:
                head = fh.read(HEADING_BYTES).decode("utf-8", "replace")
        except OSError:
            continue
        for line in head.splitlines():
            if line.startswith("# "):
                return line[2:].strip()
    return ""


def _one_line(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:limit] + ("…" if len(text) > limit else "")
