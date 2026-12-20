"""The office improving its own code (`self_improve` in config.yaml).

1. Review: what went wrong in the runs since the last review (failed runs, tool errors, failed checks, looping or
   stalled runs, deviations from the plan) becomes a digest, the description of one ticket on the office's own
   project. The ticket follows the `code` workflow: the AI picks the one change worth making, codes and tests it, or
   ends the ticket with `self_improve_skip` when nothing is worth changing. Reviews start on a clock, when runs went
   wrong, or from the Settings page; limits (`max_open`, `max_per_day`) keep it from running in circles, and runs of
   its own tickets never start a review.
2. Drive: its own tickets pass their stage gates (`auto_approve`) and are merged at stage pr (`auto_merge`): the merge
   runs the project's tests on the merge result first, a failure leaves main where it was.
3. Restart: after a merge, no new run starts and the runs in progress stop at their next tool call, their session
   kept for the turn after the restart (AO-83); past `restart_yield_min` the ones still in a tool are cut with the
   recovery note, but never in a check, a git command that writes or a merge: those end first. When the runs are
   over, a marker is written and the office exits with RESTART_EXIT. `minions supervise` (supervise.py) starts the new code (`uv sync` when the dependencies
   changed) and rolls main back when it does not come up. On the next start the marker says which: a rollback sends
   the ticket back to build with the reason; the work waiting in the queue goes on either way. A merge of any other
   ticket that changes src/minions of the office's project restarts it the same way (AO-74, even with
   `self_improve.enabled` off); a rollback then only comments on that ticket, a person decides.

Without `minions supervise` the office never exits by itself: the merge stays, a person restarts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import minions
from minions.domain.errors import OfficeError
from minions.domain.ids import utcnow
from minions.domain.team import OFFICE_ID
from minions.domain.work import InteractionKind, Project, ProjectAccess, Ticket, TicketStatus
from minions.services.checks import command_list

if TYPE_CHECKING:
    from minions.app import Office

log = logging.getLogger(__name__)

BY = "self-improve"
RESTART_EXIT = 75  # the office asks its supervisor for a restart on the new code
SUPERVISED_ENV = "MINIONS_SUPERVISED"
HOLD_PREFIX = "restart sau "  # the scheduler's hold while a merged change waits for its restart
MARKER = "self_restart.json"  # written before the exit: which ticket, main before and after the merge
RESULT = "self_restart_result.json"  # written by the supervisor when it rolled back
EXIT_REQUESTED = "exit-requested.json"  # written when the office asks to exit: the supervisor kills it if it does not (AO-86)
MAX_ROLLBACKS = 2  # a change rolled back this many times is given up
DIGEST_LIMIT = 9000
USUAL_MIN_RUNS = 5  # a stage with fewer main runs than this is compared with all stages
OPEN_STATES = ("open", "merged", "restarting")
CLOSED = {TicketStatus.DONE, TicketStatus.CANCELLED}
SHELL_TOOLS = {"Bash", "PowerShell"}
# git commands that a cut would leave half done (a merge with conflicts in the tree, a rebase stopped midway)
GIT_WRITE = re.compile(r"\bgit\b[^|;&\n]*?\b(merge|commit|rebase|cherry-pick|revert|pull)\b")


def _must_finish(tool: str, args: dict[str, Any]) -> bool:
    """A tool call a restart waits for even past its limit: the checks of stage_complete or a git command that writes."""
    return tool == "stage_complete" or (tool in SHELL_TOOLS and GIT_WRITE.search(str(args.get("command") or "")) is not None)


def code_root() -> Path:
    """The git folder this office's code runs from (src/minions → the repository)."""
    return Path(minions.__file__).resolve().parents[2]


def supervised() -> bool:
    return os.environ.get(SUPERVISED_ENV) == "1"


async def _git(repo: Path, *args: str) -> tuple[int, str]:
    from minions.services.merges import _git as git

    return await git(repo, *args)


class SelfImproveService:
    def __init__(self, office: Office, clock: Callable[[], float] = time.time) -> None:
        self.office = office
        self.clock = clock
        self._yield_since: float | None = None  # when the runs in progress were asked to stop for the restart
        self._merge_tried: dict[int, int] = {}  # ticket → the stage run a merge was last tried for (no retry loop)
        # other tickets' merges that changed the running code (AO-74): in memory only, the restart they wait for
        # ends this process; the self_improve table stays for self-improvement tickets (signals and limits read it)
        self._restart_queue: list[dict[str, Any]] = []

    @property
    def config(self) -> Any:
        return self.office.settings.self_improve

    # ---- the project and what must hold before anything starts ---------------------------------------------

    async def project(self) -> Project | None:
        wanted = self.config.project
        root = code_root()
        for project in await self.office.projects.list():
            if wanted and wanted in (project.id, project.name):
                return project
            if not wanted and project.path and Path(project.path).resolve() == root:
                return project
        return None

    async def problems(self) -> list[str]:
        """Why the office cannot improve itself now (empty: it can)."""
        if not self.config.enabled:
            return ["đang tắt (self_improve.enabled trong config.yaml)"]
        project = await self.project()
        if project is None:
            return [f"chưa có project trỏ vào thư mục code đang chạy ({code_root()}); thêm ở Cài đặt › Repo hoặc đặt self_improve.project"]
        out = []
        if project.access != ProjectAccess.WORKTREE:
            out.append(f"project {project.name} phải ở chế độ worktree (mỗi ticket một nhánh) để merge và quay lui được")
        repo = Path(project.path or "")
        code, branch = await _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        branch = branch.strip()
        if code != 0:
            out.append(f"{repo} không phải repo git")
        elif branch != project.main_branch:
            out.append(f"nhánh chính của project là «{project.main_branch}» nhưng code đang chạy ở nhánh «{branch}»: merge sẽ không đổi code đang chạy")
        if not command_list(project.profile or {}, "test"):
            out.append(f"project {project.name} chưa có lệnh test (Cài đặt › Repo): không có test thì bản merge không được kiểm, AI không tự merge")
        code, dirty = await _git(repo, "status", "--porcelain", "--untracked-files=no")
        if code == 0 and dirty.strip():
            out.append(f"thư mục {repo} có thay đổi chưa commit ({len(dirty.strip().splitlines())} file): commit trước thì mới merge được")
        return out

    # ---- state ------------------------------------------------------------------------------------------

    async def rows(self, *states: str) -> list[dict[str, Any]]:
        where = f"WHERE state IN ({','.join('?' * len(states))})" if states else ""
        rows = await self.office.db.fetchall(f"SELECT * FROM self_improve {where} ORDER BY created_at DESC LIMIT 50", tuple(states))
        return [dict(r) for r in rows]

    async def _set(self, ticket_id: int, state: str, **fields: Any) -> None:
        sets = ", ".join(["state = ?", "updated_at = ?", *(f"{k} = ?" for k in fields)])
        await self.office.db.execute(f"UPDATE self_improve SET {sets} WHERE ticket_id = ?", (state, utcnow(), *fields.values(), ticket_id))

    async def is_own(self, ticket_id: int | None) -> bool:
        if ticket_id is None:
            return False
        root = await self.office.tickets.root_of(ticket_id)
        return await self.office.db.fetchone("SELECT 1 FROM self_improve WHERE ticket_id = ?", (root.id,)) is not None

    async def status(self) -> dict[str, Any]:
        project = await self.project()
        tickets = []
        for row in await self.rows():
            try:
                key = (await self.office.tickets.get(row["ticket_id"])).key
            except OfficeError:
                continue
            tickets.append({"ticket": key, "state": row["state"], "reason": row["reason"], "note": row["note"], "created_at": row["created_at"],
                            "after": (row["after_sha"] or "")[:8]})
        return {"enabled": self.config.enabled, "supervised": supervised(), "project": project.name if project else None,
                "problems": await self.problems(), "tickets": tickets[:10], "config": self.config.model_dump(),
                "holding": self.office.scheduler.hold}

    # ---- 1. review -----------------------------------------------------------------------------------------

    async def _last_review(self) -> str | None:
        row = await self.office.db.fetchone("SELECT MAX(created_at) AS at FROM self_improve")
        return row["at"] if row and row["at"] else None

    async def digest(self, since: str) -> tuple[str, int, int]:
        """What went wrong in runs finished since `since` (runs of self-improvement tickets left out), how many
        signals were found and how many of them are light ones (see `corrections`; here: minor deviations).
        Shaped and capped: grouped, newest first, never raw logs."""
        db = self.office.db
        own = "AND (r.ticket_id IS NULL OR r.ticket_id NOT IN (SELECT ticket_id FROM self_improve))"
        runs = await db.fetchall(
            # the stage the run worked in, not the one the ticket stands at now
            f"SELECT r.id, r.status, r.error, r.error_kind, r.ticket_id, r.kind, r.purpose, t.key, s.stage FROM runs r "
            f"LEFT JOIN tickets t ON t.id = r.ticket_id LEFT JOIN stage_runs s ON s.id = r.stage_run_id "
            f"WHERE r.finished_at >= ? {own} ORDER BY r.finished_at DESC LIMIT 200",
            (since,),
        )
        names = {r["id"]: f"{r['key'] or r['kind']}{'/' + r['stage'] if r['stage'] else ''} ({r['id']})" for r in runs}
        people, corrections, light = await self.corrections(since)
        if not names:
            return people[:DIGEST_LIMIT], corrections, light
        marks = ",".join("?" * len(names))
        events = await db.fetchall(
            f"SELECT run_id, kind, payload_json FROM run_events WHERE run_id IN ({marks}) "
            "AND kind IN ('tool_use', 'tool_result', 'health', 'check', 'deviation') ORDER BY id DESC LIMIT 4000",
            tuple(names),
        )
        tool_of: dict[str, str] = {}
        tool_errors: dict[str, list[str]] = {}
        health, checks, deviations = [], [], []
        for e in events:
            try:
                p = json.loads(e["payload_json"])
            except ValueError:
                continue
            where = names.get(e["run_id"], e["run_id"])
            if e["kind"] == "tool_use":
                tool_of[str(p.get("id"))] = str(p.get("tool") or "?")
            elif e["kind"] == "tool_result" and p.get("error"):
                tool_errors.setdefault(str(p.get("id")), []).append(f"{where}: {str(p.get('text') or '')[:240]}")
            elif e["kind"] == "health" and p.get("state") not in (None, "ok", "working"):
                health.append(f"- [{p.get('state')}] {where}: {str(p.get('title') or '')[:300]}")
            elif e["kind"] == "check" and p.get("status") == "failed":
                checks.append(f"- {p.get('id')} — {where}: {str(p.get('summary') or '')[:300]}")
            elif e["kind"] == "deviation":
                deviations.append(f"- {where}: {str(p.get('what') or '')[:300]} (vì: {str(p.get('why') or '')[:200]})")
                if not p.get("major"):
                    light += 1
        by_tool: dict[str, list[str]] = {}
        for call_id, lines in tool_errors.items():
            by_tool.setdefault(tool_of.get(call_id, "?"), []).extend(lines)
        failed = [f"- {names[r['id']]} [{r['status']}{'/' + r['error_kind'] if r['error_kind'] else ''}]: {str(r['error'] or '')[:300]}"
                  for r in runs if r["status"] in ("failed", "cancelled") or r["error"]]
        parts = []
        if failed:
            parts.append("## Run lỗi\n" + "\n".join(failed[:15]))
        if by_tool:
            lines = [f"- {tool} ×{len(items)}\n" + "\n".join(f"    {x}" for x in items[:3]) for tool, items in sorted(by_tool.items(), key=lambda kv: -len(kv[1]))]
            parts.append("## Tool trả lỗi\n" + "\n".join(lines[:12]))
        if health:
            parts.append("## Lặp / treo / chậm\n" + "\n".join(health[:12]))
        if checks:
            parts.append("## Check không qua\n" + "\n".join(checks[:12]))
        if deviations:
            parts.append("## Làm khác plan\n" + "\n".join(deviations[:8]))
        count = len(failed) + sum(len(v) for v in by_tool.values()) + len(health) + len(checks) + len(deviations) + corrections
        # what people had to correct comes first: it says most plainly where the AI went wrong (AO-33)
        text = f"{len(runs)} run kết thúc từ {since}.\n\n" + "\n\n".join(([people] if people else []) + parts)
        return (text[:DIGEST_LIMIT] + ("\n…(đã cắt)" if len(text) > DIGEST_LIMIT else "")), count, light

    async def corrections(self, since: str) -> tuple[str, int, int]:
        """What people had to correct since `since` (AO-33): gates sent back and the notes left at a gate, checks waived,
        statuses forced, directions given mid-work, stages reopened, and runs that cost or lasted far more than usual.
        Each line names its ticket. Self-improvement tickets are left out. Also returns how many lines are light
        signals (a command waiting for a person, a direction given mid-work): alone they open no ticket (AO-68)."""
        db = self.office.db
        own = "ticket_id NOT IN (SELECT ticket_id FROM self_improve)"
        keys = {r["id"]: r["key"] for r in await db.fetchall("SELECT id, key FROM tickets")}

        def cut(text: Any, limit: int = 240) -> str:
            return " ".join(str(text or "").split())[:limit]

        rejected, notes = [], []
        for row in await db.fetchall(
            f"SELECT ticket_id, payload_json, response_json FROM interactions WHERE kind = 'approve_stage' AND status = 'answered' AND resolved_at >= ? AND {own} "
            "ORDER BY resolved_at DESC LIMIT 100",
            (since,),
        ):
            answer, card = json.loads(row["response_json"] or "{}"), json.loads(row["payload_json"] or "{}")
            where = f"{keys.get(row['ticket_id'], '?')}/{card.get('stage') or '?'}"
            if answer.get("approved") is False:
                rejected.append(f"- {where}: {cut(answer.get('note')) or '(không ghi lý do)'}")
            elif cut(answer.get("note")):
                notes.append(f"- {where}: {cut(answer.get('note'))}")
        waived, forced = [], []
        for row in await db.fetchall(
            f"SELECT ticket_id, action, outcome, detail_json FROM audit_log WHERE action IN ('stage:waive', 'ticket:force_status') AND ts >= ? AND {own} ORDER BY id DESC LIMIT 100",
            (since,),
        ):
            detail = json.loads(row["detail_json"] or "{}")
            key = keys.get(row["ticket_id"], "?")
            if row["action"] == "stage:waive" and row["outcome"] == "waived":
                waived.append(f"- {key}/{detail.get('stage') or '?'}: miễn {detail.get('check') or '?'} — {cut(detail.get('reason'))}")
            elif row["action"] == "ticket:force_status":
                forced.append(f"- {key}: {detail.get('from')} → {detail.get('to')} — {cut(detail.get('reason'))}")
        steers, reopened = [], []
        # a direction the office gave itself (a merge sent back, AO-51) is no correction by a person
        for row in await db.fetchall(
            f"SELECT ticket_id, author_kind, body FROM comments WHERE created_at >= ? AND {own} "
            "AND ((author_kind = 'steer' AND author_id IS NOT ?) OR body LIKE '↩️ Quay lại giai đoạn%') ORDER BY id DESC LIMIT 100",
            (since, OFFICE_ID),
        ):
            line = f"- {keys.get(row['ticket_id'], '?')}: {cut(row['body'], 300)}"
            (steers if row["author_kind"] == "steer" else reopened).append(line)
        heavy = await self._heavy_runs(since, keys)
        # where the AI stood still waiting on a person or on another ticket, and what the policy refused it
        asked: dict[str, list[str]] = {}
        for row in await db.fetchall(
            f"SELECT ticket_id, payload_json FROM interactions WHERE kind = 'approve_tool' AND created_at >= ? AND {own} ORDER BY created_at DESC LIMIT 200",
            (since,),
        ):
            card = json.loads(row["payload_json"] or "{}")
            asked.setdefault(keys.get(row["ticket_id"], "?"), []).append(cut((card.get("input") or {}).get("command") or card.get("target") or card.get("tool"), 120))
        tool_asks = [f"- {key} ×{len(cmds)}, ví dụ: `{cmds[0]}`" for key, cmds in asked.items()]
        denied = [
            f"- {keys.get(row['ticket_id'], '?')}: `{cut(row['target'], 140)}` — {cut(json.loads(row['detail_json'] or '{}').get('detail'), 160)}"
            for row in await db.fetchall(
                f"SELECT ticket_id, target, detail_json FROM audit_log WHERE outcome = 'denied' AND ts >= ? AND {own} ORDER BY id DESC LIMIT 50",
                (since,),
            )
        ]
        waits: dict[str, list[str]] = {}
        for row in await db.fetchall(
            f"SELECT ticket_id, body FROM comments WHERE created_at >= ? AND {own} AND body LIKE '⏸ Tạm chờ%' ORDER BY id DESC LIMIT 200",
            (since,),
        ):
            waits.setdefault(keys.get(row["ticket_id"], "?"), []).append(cut(row["body"], 160))
        queued = [f"- {key} phải chờ {len(lines)} lần, gần nhất: {lines[0]}" for key, lines in waits.items() if len(lines) >= 2]
        groups = [
            ("AI phải chờ người duyệt lệnh", tool_asks, 8), ("Lệnh bị policy chặn", denied, 8), ("Ticket xếp hàng chờ ticket khác nhiều lần", queued, 6),
            ("Cổng bị người từ chối", rejected, 10), ("Ghi chú của người khi duyệt cổng", notes, 10), ("Người phải chỉ dẫn giữa chừng", steers, 10),
            ("Stage bị mở lại", reopened, 8), ("Check được miễn", waived, 8), ("Trạng thái bị ép", forced, 8), ("Run tốn hoặc lâu bất thường", heavy, 6),
        ]  # fmt: skip
        parts = [f"## {title}\n" + "\n".join(lines[:limit]) for title, lines, limit in groups if lines]
        return "\n\n".join(parts), sum(len(lines) for _title, lines, _limit in groups), len(tool_asks) + len(steers)

    async def _heavy_runs(self, since: str, keys: dict[int, str]) -> list[str]:
        """Runs since `since` far above the usual: 3 times the median cost or time of the last 200 main runs (no
        reviewer or crosscheck) of the same stage, or of all stages when that stage has fewer than USUAL_MIN_RUNS."""
        db = self.office.db
        seconds = "(julianday(r.finished_at) - julianday(r.started_at)) * 86400 AS seconds"
        usual = await db.fetchall(
            f"SELECT r.cost_usd, {seconds}, s.stage FROM runs r LEFT JOIN stage_runs s ON s.id = r.stage_run_id "
            "WHERE r.ticket_id IS NOT NULL AND r.finished_at IS NOT NULL AND r.purpose IS NULL ORDER BY r.finished_at DESC LIMIT 200"
        )
        by_stage: dict[str, list[Any]] = {}
        for row in usual:
            if row["stage"]:
                by_stage.setdefault(row["stage"], []).append(row)

        def median(rows: list[Any], column: str) -> float:
            values = sorted(float(r[column] or 0) for r in rows if float(r[column] or 0) > 0)
            return values[len(values) // 2] if values else 0.0

        heavy = []
        for row in await db.fetchall(
            f"SELECT r.id, r.ticket_id, r.cost_usd, {seconds}, s.stage FROM runs r LEFT JOIN stage_runs s ON s.id = r.stage_run_id "
            "WHERE r.ticket_id IS NOT NULL AND r.finished_at >= ? AND r.ticket_id NOT IN (SELECT ticket_id FROM self_improve) "
            "ORDER BY r.cost_usd DESC LIMIT 200",
            (since,),
        ):
            stage = row["stage"] if len(by_stage.get(row["stage"], [])) >= USUAL_MIN_RUNS else None
            sample = by_stage[stage] if stage else usual
            cost_mid, time_mid = median(sample, "cost_usd"), median(sample, "seconds")
            cost, spent = float(row["cost_usd"] or 0), float(row["seconds"] or 0)
            dear = cost_mid > 0 and cost >= max(3 * cost_mid, 1.0)
            long = time_mid > 0 and spent >= max(3 * time_mid, 1800)
            if dear or long:
                where = f"{keys.get(row['ticket_id'], '?')}{'/' + row['stage'] if row['stage'] else ''}"
                usual_in = f"thường ở {stage}" if stage else "thường"
                heavy.append(f"- {where} ({row['id']}): ${cost:.2f}, {spent / 60:.0f} phút ({usual_in}: ${cost_mid:.2f}, {time_mid / 60:.0f} phút)")
        return heavy

    async def review(self, reason: str, *, manual: bool = False) -> Ticket | None:
        """Open one self-improvement ticket from what went wrong since the last review. None when a limit or a
        problem stops it, or (unless asked by a person) nothing went wrong."""
        if await self.problems():
            if manual:
                raise OfficeError("Chưa tự cải tiến được: " + "; ".join(await self.problems()))
            return None
        if len(await self.rows(*OPEN_STATES)) >= self.config.max_open:
            if manual:
                raise OfficeError(f"Đang có {self.config.max_open} ticket tự cải tiến chưa xong")
            return None
        day = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        made = await self.office.db.fetchone("SELECT COUNT(*) AS n FROM self_improve WHERE created_at >= ?", (day,))
        if int(made["n"]) >= self.config.max_per_day:
            if manual:
                raise OfficeError(f"Đã mở {self.config.max_per_day} ticket tự cải tiến trong 24 giờ qua")
            return None
        since = await self._last_review() or "2000-01-01"  # the first review reads the whole history
        digest, signals, _light = await self.digest(since)
        if not signals and not manual:
            return None
        project = await self.project()
        assert project is not None
        office = self.office
        ticket = await office.tickets.create(
            f"Tự cải tiến: {reason}",
            description=_brief(reason, digest or "Không có tín hiệu lỗi nào từ lần soi trước: tự tìm chỗ đáng cải tiến nhất trong cách office chạy."),
            type="task",
            project_id=project.id,
            created_by=BY,
        )
        now = utcnow()
        await office.db.execute(
            "INSERT INTO self_improve(ticket_id, reason, state, created_at, updated_at) VALUES (?, ?, 'open', ?, ?)",
            (ticket.id, reason, now, now),
        )
        log.info("self-improvement %s opened: %s", ticket.key, reason)
        await office.stages.start(ticket.id, template="code", by=BY)
        return await office.tickets.leave_queue(ticket.id)

    async def skip(self, ticket_id: int, reason: str, run_id: str | None = None) -> Ticket:
        """The AI found nothing worth changing: the ticket ends, nothing is merged. `run_id`: the run calling it, kept
        running so the ticket is cancelled before its turn ends (a cancelled run would put the ticket back to todo, AO-68)."""
        root = await self.office.tickets.root_of(ticket_id)
        if not await self.is_own(root.id):
            raise OfficeError("Chỉ dùng được trên ticket tự cải tiến")
        await self._set(root.id, "skipped", note=reason[:1000])
        await self.office.tickets.add_comment(root.id, f"Không có gì đáng sửa: {reason}", author_kind="system", author_id=None)
        ticket = await self.office.tickets.transition(root.id, TicketStatus.CANCELLED, by=BY, comment="Tự cải tiến: bỏ qua")
        await self.office.stages.stop(root.id, by=BY, reason="không có gì đáng sửa", keep_run=run_id)
        return ticket

    # ---- 2. drive its own tickets ------------------------------------------------------------------------------

    async def _drive(self) -> None:
        office = self.office
        for row in await self.rows("open"):
            try:
                ticket = await office.tickets.get(row["ticket_id"])
            except OfficeError:
                continue
            # the newest merge first, even on a ticket that closed right after it (the office must still restart
            # on it); one already rolled back (its sha is still on the row) is not merged again
            merges = [p for p in await office.tickets.work_products(ticket.id) if p.get("kind") == "merge"]
            merge = merges[-1] if merges else None
            if merge is not None and _sha(merge) != (row["after_sha"] or ""):
                await self._merged(ticket, merge)
                continue
            if ticket.status in CLOSED:
                await self._set(ticket.id, "closed")
                continue
            if ticket.status == TicketStatus.BLOCKED and await office.tickets.queue_blockers(ticket.id):
                ticket = await office.tickets.leave_queue(ticket.id)
            if self.config.auto_approve:
                for item in await office.interactions.pending(ticket_id=ticket.id):
                    if item.kind == InteractionKind.APPROVE_STAGE:
                        try:
                            await office.stages.answer_gate(item, {"approved": True, "note": "tự duyệt (tự cải tiến)"}, by=BY)
                        except OfficeError as exc:
                            log.info("self-improvement %s: gate not passed: %s", ticket.key, exc)
            if self.config.auto_merge:
                await self._try_merge(ticket)
        for row in await self.rows("merged", "live", "rolled_back"):
            ticket = await office.tickets.get(row["ticket_id"])
            if ticket.status in CLOSED and row["state"] == "live":
                await self._set(ticket.id, "closed")

    async def _try_merge(self, ticket: Ticket) -> None:
        office = self.office
        panel = await office.merges.panel(ticket.key)
        if not panel.get("available") or not panel.get("ready"):
            return
        srun = await office.stages.current_run(ticket)
        if srun is None or self._merge_tried.get(ticket.id) == srun.id:
            return  # one try per finished PR stage: a refusal is on the timeline, the AI redoes the stage
        self._merge_tried[ticket.id] = srun.id
        try:
            await office.merges.start(ticket.key, by=BY)
        except OfficeError as exc:
            log.info("self-improvement %s: merge refused: %s", ticket.key, exc)

    async def _merged(self, ticket: Ticket, merge: dict[str, Any]) -> None:
        project = await self.project()
        after = _sha(merge)
        before = ""
        if project is not None and after:
            code, out = await _git(Path(project.path or ""), "rev-parse", f"{after}^1")
            before = out.strip() if code == 0 else ""
        await self._set(ticket.id, "merged", before_sha=before, after_sha=after)
        log.info("self-improvement %s merged %s", ticket.key, after[:8])

    async def after_merge(self, ticket: Ticket, project: Project, sha: str) -> None:
        """A ticket that is not a self-improvement one merged `sha` (AO-74): when it changed src/minions of the
        office's own project, the office restarts on it like after a self-improvement merge."""
        own_project = await self.project()
        if own_project is None or project.id != own_project.id or await self.is_own(ticket.id):
            return
        repo = Path(project.path or "")
        code, before = await _git(repo, "rev-parse", f"{sha}^1")
        if code != 0:
            return
        code, changed = await _git(repo, "diff", "--name-only", before.strip(), sha, "--", "src/minions")
        if code != 0 or not changed.strip():
            return
        self._restart_queue.append({"ticket_id": ticket.id, "before": before.strip(), "after": sha, "told": False})
        log.info("%s merged %s into the office's own code: restart due", ticket.key, sha[:8])

    # ---- 3. restart ------------------------------------------------------------------------------------------

    async def _restart_if_due(self) -> None:
        office = self.office
        pending = await self.rows("merged") if self.config.enabled else []
        if (not pending and not self._restart_queue) or not self.config.auto_restart:
            self._release_hold()
            return
        row = pending[0] if pending else None
        merges = [{"ticket_id": row["ticket_id"], "before": row["before_sha"], "after": row["after_sha"]}] if row is not None else []
        merges += self._restart_queue
        ticket = await office.tickets.get(merges[0]["ticket_id"] if row is not None else merges[-1]["ticket_id"])
        if not supervised():
            self._release_hold()
            await self._tell_restart_by_hand(row)
            return
        office.scheduler.hold = f"{HOLD_PREFIX}{ticket.key}"  # no new run: the ones in progress stop first
        if not await self._runs_stopped():
            return
        before, after = await self._span(merges)
        others = [m["ticket_id"] for m in merges if m["ticket_id"] != ticket.id]
        marker = {"ticket_id": ticket.id, "key": ticket.key, "before": before, "after": after, "own": row is not None, "others": others,
                  "repo": str(code_root()), "at": utcnow()}
        (office.settings.data_dir / MARKER).write_text(json.dumps(marker), encoding="utf-8")
        if row is not None:
            await self._set(ticket.id, "restarting")
        self._restart_queue.clear()
        for merge in merges:
            await office.tickets.add_comment(merge["ticket_id"], f"Đã merge {merge['after'][:8]}: office khởi động lại để chạy bản mới.",
                                             author_kind="system", author_id=None)
        office.request_exit(RESTART_EXIT)

    async def _runs_stopped(self) -> bool:
        """Ask the ticket runs in progress to stop at their next tool call (AO-83). True when no run is left, or when
        past `restart_yield_min` none is in a step that must finish (`_must_finish`, a merge) and the rest were cut."""
        office = self.office
        if self._yield_since is None:
            self._yield_since = self.clock()
        busy = office.scheduler.busy()
        for item in busy:
            if item["ticket_id"] is not None:
                await self._yield(item["run_id"])
        if not office.scheduler.running and not office.merges.merging():
            return True
        if self.clock() - self._yield_since < self.config.restart_yield_min * 60 or office.merges.merging():
            return False
        for item in busy:
            if any(_must_finish(tool, args) for tool, args in office.runs.activity.open_calls(item["run_id"])):
                return False
        await office.restart.cut_runs()
        return True

    async def _yield(self, run_id: str) -> None:
        office = self.office
        office.executor.yield_run(run_id)
        gate = office.gates.get(run_id)
        if gate is not None and gate.yielded and not office.runs.activity.open_calls(run_id):
            await office.runtime.cancel(run_id)  # a call was held back and the AI still did not end its turn

    def hold_view(self) -> dict[str, Any] | None:
        """The page's band while a merged change waits for its restart: the ticket, since when, the runs still going."""
        hold = self.office.scheduler.hold or ""
        if not hold.startswith(HOLD_PREFIX) or self._yield_since is None:
            return None
        return {"ticket": hold.removeprefix(HOLD_PREFIX), "since": self._yield_since, "runs": len(self.office.scheduler.busy())}

    async def _span(self, merges: list[dict[str, Any]]) -> tuple[str, str]:
        """Main before the first of `merges` and after the last: one restart runs them all, so the supervisor syncs
        the dependencies of all of them and a rollback undoes all of them."""
        if len(merges) == 1:
            return merges[0]["before"], merges[0]["after"]
        repo = code_root()
        before = merges[0]["before"]
        for merge in merges[1:]:
            if (await _git(repo, "merge-base", "--is-ancestor", merge["before"], before))[0] == 0:
                before = merge["before"]
        code, head = await _git(repo, "rev-parse", "HEAD")
        return before, head.strip() if code == 0 else merges[-1]["after"]

    async def _tell_restart_by_hand(self, row: dict[str, Any] | None) -> None:
        """Without the supervisor nothing restarts: each merged ticket says so once."""
        text = "Đã merge. Office không chạy dưới `minions supervise` nên không tự restart: khởi động lại office để chạy bản mới."
        if row is not None and row["note"] != "chờ restart":
            await self._set(row["ticket_id"], "merged", note="chờ restart")
            await self.office.tickets.add_comment(row["ticket_id"], text, author_kind="system", author_id=None)
        for merge in self._restart_queue:
            if not merge["told"]:
                merge["told"] = True
                await self.office.tickets.add_comment(merge["ticket_id"], text, author_kind="system", author_id=None)

    async def _tell_restart_result(self, ticket_id: int, marker: dict[str, Any], result: dict[str, Any]) -> None:
        """How the restart went, on a ticket that is not a self-improvement one: a person decides what a rollback means."""
        try:
            ticket = await self.office.tickets.get(ticket_id)
        except OfficeError:
            return
        if result.get("rolled_back"):
            reason = str(result.get("reason") or "bản mới không khởi động được")[-3000:]
            text = f"↩️ Bản mới không chạy được nên đã quay về {str(marker.get('before'))[:8]}.\n\n```\n{reason}\n```"
        else:
            text = f"✅ Office đã chạy bản mới {str(marker.get('after'))[:8]}."
        await self.office.tickets.add_comment(ticket.id, text, author_kind="system", author_id=None)

    def _release_hold(self) -> None:
        """Clear the hold only when it is this service's: a restart a person asked for keeps its own (AO-41)."""
        self._yield_since = None
        if (self.office.scheduler.hold or "").startswith(HOLD_PREFIX):
            self.office.scheduler.hold = None

    async def after_start(self) -> None:
        """Once the office is up: how the last restart went. A rollback sends the ticket back to build."""
        office = self.office
        data = office.settings.data_dir
        marker_path, result_path = data / MARKER, data / RESULT
        if not marker_path.exists():
            return
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {}
        except ValueError:
            marker, result = {}, {}
        marker_path.unlink(missing_ok=True)
        result_path.unlink(missing_ok=True)
        for other in marker.get("others") or []:
            await self._tell_restart_result(other, marker, result)
        ticket_id = marker.get("ticket_id")
        if not ticket_id:
            return
        own = marker.get("own", True)  # markers written before AO-74 were all self-improvement ones
        if not own:
            await self._tell_restart_result(ticket_id, marker, result)
            return
        try:
            ticket = await office.tickets.get(ticket_id)
        except OfficeError:
            return
        if not result.get("rolled_back"):
            await self._set(ticket.id, "live", note="")
            await office.tickets.add_comment(ticket.id, f"✅ Office đã chạy bản mới {str(marker.get('after'))[:8]}.", author_kind="system", author_id=None)
            return
        reason = str(result.get("reason") or "bản mới không khởi động được")[-3000:]
        row = await office.db.fetchone("SELECT note FROM self_improve WHERE ticket_id = ?", (ticket.id,))
        tries = str(row["note"] if row else "").count("[rollback]") + 1
        await self._set(ticket.id, "rolled_back" if tries >= MAX_ROLLBACKS else "open", note=" ".join(["[rollback]"] * tries))
        await office.tickets.add_comment(
            ticket.id, f"↩️ Bản mới không chạy được nên đã quay về {str(marker.get('before'))[:8]} (lần {tries}).\n\n```\n{reason}\n```",
            author_kind="system", author_id=None,
        )
        if tries >= MAX_ROLLBACKS:
            await office.stages.stop(ticket.id, by=BY, reason=f"quay lui {tries} lần, dừng tự cải tiến ticket này")
            return
        self._merge_tried.pop(ticket.id, None)
        await office.stages.reopen(ticket.id, "build", reason=f"bản merge không khởi động được, đã quay lui:\n{reason[-1500:]}", by=BY)

    # ---- the loop --------------------------------------------------------------------------------------------

    async def tick(self) -> None:
        # the restart after another ticket's merge to the office's code runs even with self-improvement off (AO-74)
        if self.config.enabled:
            await self._drive()
        await self._restart_if_due()
        if not self.config.enabled or self.office.scheduler.hold:
            return
        await self._review_if_due()

    async def _review_if_due(self) -> None:
        last = await self._last_review()
        now = datetime.now(UTC)
        every = self.config.review_every_h
        # too few signals, or only light ones, open nothing: the last review stays where it was, so they add up
        if every > 0 and (last is None or datetime.fromisoformat(last) <= now - timedelta(hours=every)):
            _, signals, light = await self.digest(last or "2000-01-01")
            if self._worth_a_ticket(signals, light):
                await self.review("soi lại theo lịch")
            return
        if self.config.on_failure and (last is None or datetime.fromisoformat(last) <= now - timedelta(seconds=self.config.min_gap_s)):
            _, signals, light = await self.digest(last or (now - timedelta(days=1)).isoformat())
            if self._worth_a_ticket(signals, light):
                await self.review(f"{signals} tín hiệu lỗi từ các run gần đây")

    def _worth_a_ticket(self, signals: int, light: int) -> bool:
        return signals >= self.config.min_signals and signals > light


def _sha(merge: dict[str, Any]) -> str:
    return str((merge.get("metadata") or {}).get("sha") or merge.get("ref") or "")


def _brief(reason: str, digest: str) -> str:
    return f"""Ticket tự cải tiến ({reason}). Code của chính office này (Minions) nằm trong project của ticket.

Dưới đây là những gì chạy chưa tốt từ lần soi trước: trước hết là chỗ người phải sửa (cổng bị từ chối, ghi chú khi duyệt,
chỉ dẫn giữa chừng, stage mở lại, check được miễn, trạng thái bị ép, run tốn bất thường), rồi tới log các run (tool call,
lệnh, check, cảnh báo của watchdog). Mỗi dòng ghi ticket nó lấy từ đó. Xem chi tiết một run bằng tool `run_events` (id run ở trong ngoặc).

Việc cần làm:
1. Tìm nguyên nhân gốc trong code. Chọn MỘT cải tiến đáng nhất: sửa lỗi của office, prompt / hướng dẫn cho AI,
   tool trả lỗi khó hiểu, check báo sai… Lỗi do môi trường máy hay do người dùng thì không sửa code.
2. Sửa gọn, có test cho đúng chỗ đó, toàn bộ test phải qua. Không đụng secrets, config của người dùng, dữ liệu trong ~/.minions.
3. Cùng một loại sửa của người lặp lại từ 2 lần (cùng ý trong ghi chú cổng, chỉ dẫn, lý do miễn check): trước hết đề xuất
   một check hoặc lint tất định bắt được nó (services/checks.py, rule loại check, ruff); thêm một dòng vào prompt / rule
   hướng dẫn chỉ là lựa chọn sau, và phải nói vì sao không viết được thành check.
4. Nếu không có gì đáng sửa: gọi `self_improve_skip` với lý do.

Bản merge vào nhánh chính sẽ chạy test lần nữa; office tự khởi động lại trên bản mới, không lên được thì tự quay về bản cũ
và ticket này quay lại bước build kèm lỗi.

# Tín hiệu
{digest}
"""
