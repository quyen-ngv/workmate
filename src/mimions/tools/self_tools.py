"""Tools of the office improving its own code (services/selfimprove.py): read back how a run went, and end a
self-improvement ticket that found nothing worth changing. Offered only while `self_improve.enabled` is on."""

from __future__ import annotations

import json
from typing import Any

from mimions.domain.errors import OfficeError

from .registry import ToolCtx, ToolDef, ToolError, schema

EVENT_KINDS = ("tool_use", "tool_result", "text", "health", "check", "deviation", "turn", "steps", "rate_limit")
LINE_LIMIT = 400


def _line(kind: str, payload: dict[str, Any]) -> str:
    if kind == "tool_use":
        body = f"{payload.get('tool')} {json.dumps(payload.get('input'), ensure_ascii=False)}"
    elif kind == "tool_result":
        body = ("LỖI " if payload.get("error") else "") + str(payload.get("text") or "")
    elif kind == "health":
        body = f"[{payload.get('state')}] {payload.get('title') or ''}"
    elif kind == "check":
        body = f"{payload.get('id')} {payload.get('status')}: {payload.get('summary') or ''}"
    else:
        body = json.dumps(payload, ensure_ascii=False)
    return f"{kind}: {body}"[:LINE_LIMIT]


async def run_events(args: dict[str, Any], ctx: ToolCtx) -> str:
    run_id = str(args.get("run_id") or "").strip()
    if not run_id:
        raise ToolError("Thiếu `run_id` (id run trong ngoặc ở phần Tín hiệu của ticket).")
    kinds = [k for k in (args.get("kinds") or []) if k in EVENT_KINDS] or list(EVENT_KINDS)
    limit = max(1, min(int(args.get("limit") or 120), 400))
    db = ctx.office.db
    run = await db.fetchone("SELECT id, status, error, error_kind, ticket_id, started_at, finished_at FROM runs WHERE id = ?", (run_id,))
    if run is None:
        raise ToolError(f"Không có run {run_id}")
    marks = ",".join("?" * len(kinds))
    rows = await db.fetchall(
        f"SELECT kind, payload_json, created_at FROM run_events WHERE run_id = ? AND kind IN ({marks}) ORDER BY id DESC LIMIT ?",
        (run_id, *kinds, limit),
    )
    lines = []
    for r in reversed(rows):
        try:
            payload = json.loads(r["payload_json"])
        except ValueError:
            continue
        lines.append(f"{r['created_at'][11:19]} {_line(r['kind'], payload if isinstance(payload, dict) else {'value': payload})}")
    head = f"Run {run['id']} [{run['status']}{'/' + run['error_kind'] if run['error_kind'] else ''}] {run['started_at']} → {run['finished_at'] or 'đang chạy'}"
    if run["error"]:
        head += f"\nLỗi: {run['error'][:1000]}"
    return head + f"\n{len(lines)} sự kiện gần nhất (cũ → mới):\n" + "\n".join(lines)


async def self_improve_skip(args: dict[str, Any], ctx: ToolCtx) -> str:
    reason = str(args.get("reason") or "").strip()
    if not reason:
        raise ToolError("Cần `reason`: vì sao không có gì đáng sửa.")
    try:
        ticket = await ctx.office.self_improve.skip(ctx.ticket_id or 0, reason, ctx.run_id)
    except OfficeError as exc:
        raise ToolError(str(exc)) from exc
    return f"{ticket.key} đã kết thúc, không merge gì. End your turn."


def _on(office: Any) -> bool:
    return bool(office.settings.self_improve.enabled)


SELF_TOOLS: list[ToolDef] = [
    ToolDef(
        "run_events",
        "Read how one run of the office went: its tool calls and results, checks, watchdog warnings, deviations, oldest "
        "first. For finding the root cause of a problem listed on a self-improvement ticket.",
        schema({"run_id": {"type": "string"}, "kinds": {"type": "array", "items": {"type": "string", "enum": list(EVENT_KINDS)}},
                "limit": {"type": "integer"}}, required=["run_id"]),
        run_events,
        read_only=True,
        activity="read",
        enabled=_on,
    ),
    ToolDef(
        "self_improve_skip",
        "On a self-improvement ticket only: end it when nothing found is worth changing in the code (an environment "
        "problem, a one-off, already fixed). Give the reason.",
        schema({"reason": {"type": "string"}}),
        self_improve_skip,
        activity="office",
        enabled=_on,
    ),
]
