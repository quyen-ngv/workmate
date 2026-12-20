"""Outcome numbers (AO-31): how many tickets closed and merged, what a ticket costs, which stage is sent back, which
check fails most. Everything is computed from what the office already stores (tickets, runs, stage_runs, interactions,
run_events, audit_log, comments); there is no table of its own."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from mimions.core.schedule import from_iso
from mimions.services.stages import WAITING_KINDS
from mimions.services.waits import REASONS

MAX_DAYS = 3650
WAIT_TICKETS_SHOWN = 30


async def outcome(db: Any, *, project_id: str | None = None, days: float = 30) -> dict[str, Any]:
    """Numbers for the stage-flow tickets of a project (None = every project) touched in the last `days` days."""
    days = min(max(days, 1), MAX_DAYS)
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    where, params = "stage_template IS NOT NULL AND updated_at >= ?", [since]
    if project_id:
        where += " AND project_id = ?"
        params.append(project_id)
    tickets = await db.fetchall(f"SELECT id, key, status, created_at, updated_at FROM tickets WHERE {where}", params)
    ids = [t["id"] for t in tickets]
    out: dict[str, Any] = {"days": days, "since": since, "project_id": project_id, "tickets": len(ids)}
    if not ids:
        return {**out, "closed": 0, "done": 0, "cancelled": 0, "open": 0, "merged": 0, "stages": [], "checks": [], "per_ticket": {}}
    marks = ",".join("?" * len(ids))
    done = [t for t in tickets if t["status"] == "done"]
    cancelled = [t for t in tickets if t["status"] == "cancelled"]
    out |= {"done": len(done), "cancelled": len(cancelled), "closed": len(done) + len(cancelled), "open": len(ids) - len(done) - len(cancelled)}

    async def audit(action: str, outcome: str | None = None) -> list[Any]:
        sql = f"SELECT ticket_id, detail_json FROM audit_log WHERE action = ? AND ts >= ? AND ticket_id IN ({marks})"
        args: list[Any] = [action, since, *ids]
        if outcome:
            sql += " AND outcome = ?"
            args.append(outcome)
        return await db.fetchall(sql, args)

    merged = {r["ticket_id"] for r in await audit("git:merge", "merged")}
    merged |= {r["ticket_id"] for r in await db.fetchall(f"SELECT DISTINCT ticket_id FROM comments WHERE body LIKE '🔓 merge:%' AND ticket_id IN ({marks})", ids)}
    forced = await audit("ticket:force_status")
    reopened = {r["ticket_id"] for r in forced if (json.loads(r["detail_json"] or "{}").get("from") in ("done", "cancelled"))}
    reopened |= {r["ticket_id"] for r in await db.fetchall(f"SELECT DISTINCT ticket_id FROM comments WHERE body LIKE '↩%' AND ticket_id IN ({marks})", ids)}
    gates = await db.fetchall(
        f"SELECT response_json, payload_json FROM interactions WHERE kind = 'approve_stage' AND status = 'answered' AND created_at >= ? AND ticket_id IN ({marks})",
        [since, *ids],
    )
    rejected: dict[str, int] = {}
    for g in gates:
        if json.loads(g["response_json"] or "{}").get("approved") is False:
            stage = json.loads(g["payload_json"] or "{}").get("stage") or "?"
            rejected[stage] = rejected.get(stage, 0) + 1
    out |= {
        "merged": len(merged),
        "merge_rate": _rate(len(merged), len(done)),
        "reopened": len(reopened),
        "reopen_rate": _rate(len(reopened), len(done) + len(cancelled)),
        "gates_answered": len(gates),
        "gates_rejected": sum(rejected.values()),
        "gates_rejected_by_stage": rejected,
        "waived": len(await audit("stage:waive", "waived")),
        "forced": len(forced),
    }

    # cost and time: per ticket (closed ones), then per stage attempt
    runs = await db.fetchall(f"SELECT ticket_id, cost_usd, started_at, finished_at FROM runs WHERE ticket_id IN ({marks}) AND status <> 'running'", ids)
    cost: dict[int, float] = {}
    busy: dict[int, float] = {}
    for r in runs:
        cost[r["ticket_id"]] = cost.get(r["ticket_id"], 0.0) + float(r["cost_usd"] or 0)
        busy[r["ticket_id"]] = busy.get(r["ticket_id"], 0.0) + _seconds(r["started_at"], r["finished_at"])
    closed_ids = [t["id"] for t in done]
    out["per_ticket"] = {
        "of": len(closed_ids),
        "cost_usd_median": _median([cost.get(i, 0.0) for i in closed_ids]),
        "cost_usd_total": round(sum(cost.values()), 2),
        "ai_minutes_median": _median([busy.get(i, 0.0) / 60 for i in closed_ids]),
        "lead_hours_median": _median([_seconds(t["created_at"], t["updated_at"]) / 3600 for t in done]),
    }
    stage_rows = await db.fetchall(f"SELECT ticket_id, stage, attempt, cost_usd, started_at, finished_at, outcome FROM stage_runs WHERE ticket_id IN ({marks})", ids)
    stages: dict[str, dict[str, Any]] = {}
    for r in stage_rows:
        if r["outcome"] == "skipped":
            continue
        s = stages.setdefault(r["stage"], {"stage": r["stage"], "attempts": 0, "tickets": set(), "cost": [], "minutes": []})
        s["attempts"] += 1
        s["tickets"].add(r["ticket_id"])
        s["cost"].append(float(r["cost_usd"] or 0))
        if r["finished_at"]:
            s["minutes"].append(_seconds(r["started_at"], r["finished_at"]) / 60)
    out["stages"] = [
        {
            "stage": s["stage"], "tickets": len(s["tickets"]), "attempts": s["attempts"],
            "attempts_per_ticket": round(s["attempts"] / max(len(s["tickets"]), 1), 2),
            "cost_usd_median": _median(s["cost"]), "minutes_median": _median(s["minutes"]), "rejected": rejected.get(s["stage"], 0),
        }
        for s in stages.values()
    ]  # fmt: skip

    # checks: which fail most, and how many failing rounds a ticket goes through
    events = await db.fetchall(
        f"SELECT r.ticket_id, e.payload_json FROM run_events e JOIN runs r ON r.id = e.run_id WHERE e.kind = 'check' AND r.ticket_id IN ({marks}) AND e.created_at >= ?",
        [*ids, since],
    )
    by_check: dict[str, dict[str, int]] = {}
    rounds: dict[int, set[str]] = {}
    for e in events:
        data = json.loads(e["payload_json"] or "{}")
        check, status = str(data.get("id") or "?"), data.get("status")
        if status == "skipped":
            continue
        c = by_check.setdefault(check, {"runs": 0, "failed": 0})
        c["runs"] += 1
        if status == "failed":
            c["failed"] += 1
            rounds.setdefault(e["ticket_id"], set()).add(str(data.get("call_id") or "").rsplit(":", 1)[-1])
    out["checks"] = sorted(
        ({"check": k, **v, "fail_rate": _rate(v["failed"], v["runs"])} for k, v in by_check.items() if v["failed"]), key=lambda c: -c["failed"]
    )[:15]
    out["failed_rounds_per_ticket"] = round(sum(len(v) for v in rounds.values()) / len(ids), 2)
    # the AI reviewer: how many of its findings were real enough to be fixed (AO-28)
    review = {"findings": 0, "serious": 0, "fixed": 0, "verified": 0, "wontfix": 0, "out_of_scope": 0}
    for row in await db.fetchall(f"SELECT review_json FROM stage_runs WHERE ticket_id IN ({marks}) AND review_json IS NOT NULL", ids):
        for f in (json.loads(row["review_json"] or "{}") or {}).get("findings") or []:
            reply = (f.get("reply") or {}).get("action")
            review["findings"] += 1
            review["serious"] += f.get("severity") in ("high", "medium")
            review["fixed"] += reply == "fixed"
            review["verified"] += bool(f.get("verified"))
            review["wontfix"] += reply == "wontfix"
            review["out_of_scope"] += f.get("scope") == "out"
    review["fix_rate"] = _rate(review["fixed"], review["findings"])
    out["review"] = review
    return out


async def waits(db: Any, *, project_id: str | None = None, days: float = 30) -> dict[str, Any]:
    """Time tickets waited in the last `days` days, by reason and by ticket (AO-47): the stretches of `ticket_waits`
    plus the cards that waited for a person. Only the part of a stretch inside the window counts; one still open
    counts up to now. Seconds."""
    days = min(max(days, 1), MAX_DAYS)
    now = datetime.now(UTC)
    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    until = now.isoformat(timespec="seconds")
    scope, params = ("AND t.project_id = ?", [project_id]) if project_id else ("", [])
    rows = await db.fetchall(
        "SELECT t.key, w.reason, w.started_at, w.ended_at FROM ticket_waits w JOIN tickets t ON t.id = w.ticket_id "
        f"WHERE (w.ended_at IS NULL OR w.ended_at > ?) {scope}",
        [since, *params],
    )
    cards = await db.fetchall(
        "SELECT t.key, 'human' AS reason, i.created_at AS started_at, i.resolved_at AS ended_at FROM interactions i "
        f"JOIN tickets t ON t.id = i.ticket_id WHERE i.kind IN ({','.join('?' * len(WAITING_KINDS))}) "
        f"AND (i.resolved_at IS NULL OR i.resolved_at > ?) {scope}",
        [*WAITING_KINDS, since, *params],
    )
    by_reason = {reason: {"reason": reason, "seconds": 0.0, "count": 0} for reason in REASONS}
    by_ticket: dict[str, dict[str, Any]] = {}
    for row in [*rows, *cards]:
        seconds = _seconds(max(row["started_at"], since), min(row["ended_at"] or until, until))
        if not seconds:
            continue
        by_reason[row["reason"]]["seconds"] += seconds
        by_reason[row["reason"]]["count"] += 1
        ticket = by_ticket.setdefault(row["key"], {"key": row["key"], "seconds": 0.0, "reasons": {}})
        ticket["seconds"] += seconds
        ticket["reasons"][row["reason"]] = ticket["reasons"].get(row["reason"], 0.0) + seconds
    tickets = sorted(by_ticket.values(), key=lambda t: -t["seconds"])
    return {"since": since, "reasons": list(by_reason.values()), "tickets": tickets[:WAIT_TICKETS_SHOWN]}


async def tracking(db: Any, *, project_id: str | None = None, days: float = 30) -> dict[str, Any]:
    """The numbers AO-78 is judged by, over runs started in the last `days` days: cost and tool calls of an understand
    run, skill and KB drafts proposed per 3 done tickets, cost of the run after a ticket, and what the team knows that
    stage prompts were given and used (stats_json.context). None where nothing was measured."""
    days = min(max(days, 1), MAX_DAYS)
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    scope, params = ("AND t.project_id = ?", [project_id]) if project_id else ("", [])
    understand = await db.fetchall(
        "SELECT r.cost_usd, r.stats_json FROM runs r JOIN stage_runs s ON s.id = r.stage_run_id JOIN tickets t ON t.id = r.ticket_id "
        f"WHERE s.stage = 'understand' AND r.status <> 'running' AND r.purpose IS NULL AND r.started_at >= ? {scope}",
        [since, *params],
    )
    learn = await db.fetchall(
        f"SELECT r.cost_usd FROM runs r JOIN tickets t ON t.id = r.ticket_id WHERE r.purpose = 'learn' AND r.started_at >= ? {scope}",
        [since, *params],
    )
    done = await db.fetchone(f"SELECT COUNT(*) AS n FROM tickets t WHERE t.status = 'done' AND t.updated_at >= ? {scope}", [since, *params])
    drafts = {"skill": 0, "memory": 0, "kb": 0}
    for row in await db.fetchall(
        f"SELECT i.payload_json FROM interactions i JOIN tickets t ON t.id = i.ticket_id WHERE i.kind = 'review_learned' AND i.created_at >= ? {scope}",
        [since, *params],
    ):
        for item in json.loads(row["payload_json"] or "{}").get("items") or []:
            drafts[item.get("type")] = drafts.get(item.get("type"), 0) + 1
    context = dict.fromkeys(("memories", "kb", "skills", "similar", "skills_used", "similar_used"), 0)
    for row in await db.fetchall(
        f"SELECT r.stats_json FROM runs r JOIN tickets t ON t.id = r.ticket_id WHERE r.stage_run_id IS NOT NULL AND r.started_at >= ? {scope}",
        [since, *params],
    ):
        for key, value in (json.loads(row["stats_json"] or "{}").get("context") or {}).items():
            context[key] = context.get(key, 0) + int(value or 0)
    done_count = int(done["n"]) if done else 0
    return {
        "understand_runs": len(understand),
        "understand_cost_usd": _mean([float(r["cost_usd"] or 0) for r in understand]),
        "understand_tool_calls": _mean([float(json.loads(r["stats_json"] or "{}").get("tool_calls") or 0) for r in understand]),
        "done": done_count,
        "drafts": drafts,
        "drafts_per_3_done": round((drafts["skill"] + drafts["kb"]) * 3 / done_count, 2) if done_count else None,
        "learn_runs": len(learn),
        "learn_cost_usd": _mean([float(r["cost_usd"] or 0) for r in learn]),
        "context": context,
    }


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def _median(values: list[float]) -> float | None:
    return round(median(values), 2) if values else None


def _seconds(start: str | None, end: str | None) -> float:
    if not start or not end:
        return 0.0
    return max((from_iso(end) - from_iso(start)).total_seconds(), 0.0)
