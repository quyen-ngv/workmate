"""Jobs that external checks started and the office waits for (AO-56).

`stage_complete` starts the job of a check with a `trigger` (services/checks.py `_job`), keeps it on the stage run
(`stage_runs.waiting_json`) and ends the AI's turn. This watcher asks the tool about each job every `poll_s`: a pass
carries the stage on like a passing stage_complete, without the AI; a fail wakes the AI with the issues and counts a
round (AO-23); a job past its deadline, or a tool that cannot answer about it, is a card for a person (wait one more
deadline, waive the check, start the job again). Everything is in the database: after a restart the same job is asked
about with the same deadline."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import external_checks
from .checks import CheckResult
from .external_checks import TOOL_ERROR, WAITING, ExternalCheck

if TYPE_CHECKING:
    from mimions.app import Office
    from mimions.domain.work import Ticket

log = logging.getLogger(__name__)

WAIT_MORE = "wait"  # the answers of the card of a job past its deadline
WAIVE = "waive"
AGAIN = "again"
CHOICES = (WAIT_MORE, WAIVE, AGAIN)
SUMMARY_MAX = 4000  # what is kept of the AI's stage_complete summary, for the stage's end when the job passes


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _key(check_id: str) -> str:
    """The JSON path of one check in waiting_json (check ids hold no quote: services/external_checks.NAME_RE)."""
    return f'$."{check_id}"'


def clock_time(iso: str) -> str:
    """HH:MM on the office machine's clock."""
    return f"{datetime.fromisoformat(iso).astimezone():%H:%M}"


def waiting_line(check_id: str, data: dict[str, Any]) -> str:
    """The activity line of a job the office waits for, e.g. "⏳ đang chờ jenkins… (từ 09:10, hạn 09:40)"."""
    return f"⏳ đang chờ {check_id.removeprefix(external_checks.PREFIX)}… (từ {clock_time(data['since'])}, hạn {clock_time(data['until'])})"


class ExternalWaitWatcher:
    def __init__(self, office: Office, interval_s: float = 5.0) -> None:
        self.office = office
        self.interval_s = interval_s  # how often the loop looks; each job is asked about every poll_s of its check
        self.clock: Callable[[], datetime] = _now

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                await self.poll()
            except Exception:  # one broken pass must not stop the watcher; the next one tries again
                log.exception("external jobs: poll failed")

    # ---- what a stage run waits for

    async def kept(self, stage_run_id: int, check_id: str) -> dict[str, Any] | None:
        row = await self.office.db.fetchone("SELECT json_extract(waiting_json, ?) AS entry FROM stage_runs WHERE id = ?", (_key(check_id), stage_run_id))
        return json.loads(row["entry"]) if row and row["entry"] else None

    async def begin(self, stage_run_id: int, check: ExternalCheck, job: str, values: dict[str, str], summary: str) -> dict[str, Any]:
        """Keep a job just started: its id, the commit and values it was started for, and its deadline."""
        if check.trigger is None:
            raise ValueError(f"{check.check_id} không khai trigger")
        now = self.clock()
        old = await self.kept(stage_run_id, check.check_id)
        entry = {
            "job": job,
            "followed": False,
            "values": values,
            "commit": values["commit"],
            "since": _iso(now),
            "until": _iso(now + timedelta(minutes=check.trigger.timeout_min)),
            "timeout_min": check.trigger.timeout_min,
            "poll_s": check.trigger.poll_s,
            "asked_at": _iso(now),
            "summary": summary.strip()[:SUMMARY_MAX],
            "v": (old or {}).get("v", 0) + 1,
        }
        await self._write(stage_run_id, check.check_id, entry)
        return entry

    def waiting_result(self, check_id: str, entry: dict[str, Any]) -> CheckResult:
        data = {"job": entry["job"], "since": entry["since"], "until": entry["until"]}
        summary = f"đang chờ job {entry['job']} (từ {clock_time(entry['since'])}, hạn {clock_time(entry['until'])})"
        return CheckResult(id=check_id, status=WAITING, summary=summary, data=data)

    async def extend(self, stage_run_id: int, check_id: str) -> CheckResult:
        """One more deadline for the same job, from now (a person's answer on the card)."""
        entry = await self.kept(stage_run_id, check_id)
        if entry is None:
            raise ValueError(f"không có job nào của {check_id} để chờ")
        now = self.clock()
        fresh = {k: v for k, v in entry.items() if k != "result"}
        fresh.update(until=_iso(now + timedelta(minutes=entry["timeout_min"])), asked_at=_iso(now), v=entry["v"] + 1)
        await self._write(stage_run_id, check_id, fresh)
        result = self.waiting_result(check_id, fresh)
        await self._replace_check(stage_run_id, result)
        return result

    async def again(self, ticket: Ticket, stage_run_id: int, check_id: str) -> CheckResult:
        """Start a new job for the same commit and values (a person's answer on the card); a tool error when it cannot."""
        office = self.office
        entry = await self.kept(stage_run_id, check_id)
        check = await self._check(ticket, check_id)
        if entry is None or check is None:
            return CheckResult(id=check_id, status="failed", summary="không còn check hay job nào để kích lại", data={TOOL_ERROR: True})
        spec = await external_checks.connection_of(office, check)
        verdict = external_checks.not_configured(check) if spec is None else await external_checks.start(office, check, spec, entry["values"])
        if verdict.status != WAITING:
            return CheckResult(id=check_id, status="failed", summary=verdict.summary, data={**verdict.data, TOOL_ERROR: True})
        fresh = await self.begin(stage_run_id, check, str(verdict.data["job"]), entry["values"], entry.get("summary") or "")
        result = self.waiting_result(check_id, fresh)
        await self._replace_check(stage_run_id, result)
        return result

    # ---- polling

    async def poll(self) -> list[str]:
        """One pass over every open stage run that waits for a job. Returns what happened, e.g. ["AO-3 ext:jenkins passed"]."""
        office = self.office
        now = self.clock()
        events: list[str] = []
        rows = await office.db.fetchall(
            "SELECT r.id, r.ticket_id, r.waiting_json FROM stage_runs r JOIN tickets t ON t.id = r.ticket_id "
            "WHERE r.finished_at IS NULL AND r.waiting_json != '{}' AND t.stage = r.stage AND t.status NOT IN ('done', 'cancelled')"
        )
        for row in rows:
            for check_id, entry in json.loads(row["waiting_json"]).items():
                if entry.get("result") or datetime.fromisoformat(entry["asked_at"]) + timedelta(seconds=entry["poll_s"]) > now:
                    continue
                said = await self._ask(row["ticket_id"], row["id"], check_id, entry)
                if said:
                    events.append(said)
        return events

    async def _ask(self, ticket_id: int, stage_run_id: int, check_id: str, entry: dict[str, Any]) -> str | None:
        """Ask about one job once and act on the answer."""
        office = self.office
        now = self.clock()
        ticket = await office.tickets.get(ticket_id)
        check = await self._check(ticket, check_id)
        if check is None or check.trigger is None:
            verdict = external_checks.Verdict("skipped", "profile của project không còn khai check này (có trigger)")
        else:
            spec = await external_checks.connection_of(office, check)
            values = {**entry["values"], "job": entry["job"]}
            if spec is None:
                verdict = external_checks.Verdict(WAITING, f"kết nối «{check.connection}» chưa được cấu hình (hoặc đang tắt)", data={"retry": True})
            elif check.trigger.follow is not None and not entry["followed"]:
                verdict = await external_checks.follow(office, check, spec, values)
                if verdict.data.get("job"):
                    entry = {**entry, "job": str(verdict.data["job"]), "followed": True}
            else:
                verdict = await external_checks.poll(office, check, spec, values)
        if verdict.status == WAITING and now < datetime.fromisoformat(entry["until"]):
            await self._write(stage_run_id, check_id, {**entry, "asked_at": _iso(now), "said": verdict.summary, "v": entry["v"] + 1}, over=entry["v"])
            return None
        if verdict.status == WAITING:
            reason = f"quá hạn {entry['timeout_min']} phút mà job {entry['job']} chưa xong (lần hỏi cuối: {verdict.summary})"
            verdict = external_checks.tool_error(check, reason, timeout=True) if check is not None else verdict
        result = CheckResult(id=check_id, status=verdict.status, summary=verdict.summary, data=verdict.data, detail=verdict.detail)
        # written only over the state this pass read: a person's answer on the card that came in meanwhile wins
        if not await self._write(stage_run_id, check_id, {**entry, "asked_at": _iso(now), "result": result.model_dump(), "v": entry["v"] + 1}, over=entry["v"]):
            log.info("job of %s on %s changed meanwhile: this pass is dropped", check_id, ticket.key)
            return None
        await self._replace_check(stage_run_id, result)
        if result.data.get(TOOL_ERROR):
            await office.stages.external_card(ticket.id, stage_run_id, result)
            return f"{ticket.key} {check_id}: chờ người"
        if result.failed:
            await office.stages.external_red(ticket.id, stage_run_id, result, entry.get("summary") or "")
            return f"{ticket.key} {check_id} failed"
        await office.stages.finish_waited(ticket.id, stage_run_id)
        return f"{ticket.key} {check_id} {result.status}"

    async def _check(self, ticket: Ticket, check_id: str) -> ExternalCheck | None:
        project = await self.office.projects.get(ticket.project_id) if ticket.project_id else None
        return next((c for c in external_checks.checks_of(project.profile if project else {}) if c.check_id == check_id), None)

    async def _write(self, stage_run_id: int, check_id: str, entry: dict[str, Any], *, over: int | None = None) -> bool:
        """Put one check's entry in waiting_json; with `over`, only when the stored entry still has that version."""
        sql = "UPDATE stage_runs SET waiting_json = json_set(waiting_json, ?, json(?)) WHERE id = ?"
        params: tuple[Any, ...] = (_key(check_id), json.dumps(entry, ensure_ascii=False), stage_run_id)
        if over is not None:
            sql += " AND json_extract(waiting_json, ?) = ?"
            params += (_key(check_id) + ".v", over)
        cur = await self.office.db.execute(sql, params)
        return cur.rowcount == 1

    async def _replace_check(self, stage_run_id: int, result: CheckResult) -> None:
        """The check's line among the stage run's results, which the gate card and the stage's end read."""
        row = await self.office.db.fetchone("SELECT checks_json FROM stage_runs WHERE id = ?", (stage_run_id,))
        checks = [result.model_dump() if c.get("id") == result.id else c for c in json.loads(row["checks_json"] or "[]")] if row else []
        await self.office.db.execute("UPDATE stage_runs SET checks_json = ? WHERE id = ?", (json.dumps(checks, ensure_ascii=False), stage_run_id))
