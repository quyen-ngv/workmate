"""Normalized activity: what the AI is doing, as short typed lines every channel shows the same way.

Raw run events come from the runtime (Claude SDK or Kiro ACP, already mapped to Claude-style tool names) and from
the engine (checks, steps, stage changes). `ActivityTracker.classify()` turns them into `Activity` records —
the classifier sits above the runtimes, so both runtimes produce the same activity.

A tool call yields two activities with the same `call_id`: one when it starts (status "running") and one when it
ends ("ok" / "error", with duration). UIs replace the first with the second.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from mimions.domain.ids import utcnow
from mimions.tools.registry import tool_def

from .failures import retry_title

# The runtime's own tools. What an office tool is comes from its definition (`ToolDef.activity`), not from a name here.
READ_TOOLS = {"Read", "NotebookRead"}
SEARCH_TOOLS = {"Grep", "Glob", "WebSearch"}
SOURCE_TOOLS = {"WebFetch"}
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}
RUNTIME_TOOLS = {"read": READ_TOOLS, "search": SEARCH_TOOLS, "source": SOURCE_TOOLS, "edit": EDIT_TOOLS, "shell": SHELL_TOOLS}
READ_COMMANDS = re.compile(r"^\s*(cat|head|tail|less|more|type|sed -n|wc|ls|dir|tree|find|git (status|log|show|diff|branch))\b")
SEARCH_COMMANDS = re.compile(r"^\s*(rg|grep|ag|findstr|git grep)\b")
NARRATION_LIMIT = 300


# What a slow office check is doing, for the "running" line of the activity (AO-19)
CHECK_DOING = {
    "repo:test": "chạy test của project (theo thay đổi, hoặc toàn bộ: xem Cài đặt)",
    "repo:build": "build project",
    "repo:setup": "cài đặt môi trường project",
    "repo:lint": "chạy lint",
    "repo:": "chạy lệnh của project",
    "tests_catch_change": "đặt code về bản main trong một bản sao tạm rồi chạy lại test, xem test có bắt được thay đổi không",
    "flaky_rerun": "chạy lại test lần nữa để xem kết quả có ổn định không",
}


def duration_text(seconds: float) -> str:
    """A duration as people say it: "~40 giây" under a minute, "~2 phút" from one minute on."""
    whole = round(seconds)
    return f"~{whole} giây" if whole < 60 else f"~{round(whole / 60)} phút"


# how a turn ended, in words that do not read as "ran out" when it simply finished
TURN_END = {
    "completed": "Xong lượt",
    "max_turns": "Dừng: chạm giới hạn số bước của một lượt",
    "error": "Lượt lỗi",
    "cancelled": "Lượt bị dừng",
    "rate_limited": "Dừng: hết hạn mức API",
}


class Activity(BaseModel):
    kind: str  # narration | thinking | read | search | source | edit | command | office | question | step | check |
    #            deviation | stage | usage | health | error | compacted
    title: str
    status: str = "ok"  # running | ok | error
    call_id: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    refs: dict[str, str] = Field(default_factory=dict)


@dataclass
class _Call:
    tool: str
    args: dict[str, Any]
    started: float
    activity: Activity
    at: str = ""  # when it started, for the page that counts the seconds


# Tools whose result waits for the office's checks: a long wait there is a test suite, never a stuck tool (AO-16 BR-2)
CHECKING_TOOLS = {"stage_complete"}


@dataclass
class ActivityTracker:
    calls: dict[str, dict[str, _Call]] = field(default_factory=dict)  # run_id → tool_use_id → call

    def forget(self, run_id: str) -> None:
        self.calls.pop(run_id, None)

    def open_calls(self, run_id: str) -> list[tuple[str, dict[str, Any]]]:
        """The tools of a run still waiting for their result: (name without the mcp prefix, input)."""
        return [(call.tool, call.args) for call in (self.calls.get(run_id) or {}).values()]

    def waiting(self, run_id: str) -> dict[str, str] | None:
        """The tool of a run that has waited longest for its result (AO-16 BR-1), or None."""
        calls = {call_id: call for call_id, call in (self.calls.get(run_id) or {}).items() if call.tool not in CHECKING_TOOLS}
        if not calls:
            return None
        call_id, call = min(calls.items(), key=lambda kv: kv[1].started)
        return {"tool": call.tool, "since": call.at, "call_id": call_id}

    def classify(self, run_id: str, kind: str, payload: dict[str, Any]) -> Activity | None:
        if payload.get("subagent"):
            return None
        if kind == "text":
            text = _one_line(str(payload.get("text", "")), NARRATION_LIMIT)
            return Activity(kind="narration", title=text) if text else None
        if kind == "thinking":
            text = _one_line(str(payload.get("text", "")), NARRATION_LIMIT)
            return Activity(kind="thinking", title=text) if text else None
        if kind == "tool_use":
            return self._start(run_id, str(payload.get("tool") or ""), payload.get("input") or {}, payload.get("id"))
        if kind == "tool_result":
            return self._end(run_id, payload)
        if kind == "check_start":
            cid = str(payload.get("id") or "")
            what = CHECK_DOING.get(cid) or CHECK_DOING.get(cid.split(":", 1)[0] + ":", "")
            last_s = payload.get("last_s")
            last = f", lần trước {duration_text(float(last_s))}" if isinstance(last_s, int | float) else ""
            return Activity(
                kind="check",
                title=f"Office đang chạy check {cid} ({payload.get('n')}/{payload.get('of')}{last}){' — ' + what if what else ''}",
                status="running",
                call_id=payload.get("call_id"),
                fields={"id": cid},
            )
        if kind == "check":
            status = str(payload.get("status"))
            icon = {"passed": "pass", "failed": "FAIL", "skipped": "bỏ qua"}.get(status, status)
            return Activity(
                kind="check",
                title=f"Check {payload.get('id')}: {icon} — {_one_line(str(payload.get('summary', '')), 160)}",
                status="error" if status == "failed" else "ok",
                call_id=payload.get("call_id"),
                fields={"id": payload.get("id"), "result": status},
                refs={"output_ref": payload["output_ref"]} if payload.get("output_ref") else {},
            )
        if kind == "steps":
            steps = payload.get("steps") or []
            done = sum(1 for s in steps if s.get("done"))
            current = next((s.get("text") for s in steps if not s.get("done")), None)
            title = f"Các bước {done}/{len(steps)}" + (f" · tiếp: {current}" if current else " · xong hết")
            return Activity(kind="step", title=title, fields={"done": done, "total": len(steps)})
        if kind == "rule" and payload.get("effect") == "delivered":
            title = f"Đưa rule {payload.get('id')} khi {payload.get('tool')} {payload.get('file')}: {_one_line(str(payload.get('title', '')), 100)}"
            return Activity(kind="rule", title=title, fields=payload)
        if kind == "rule":
            return Activity(
                kind="rule",
                title=f"Rule {payload.get('id')} chặn {payload.get('tool')}: {_one_line(str(payload.get('title', '')), 100)}",
                status="error",
                fields=payload,
            )
        if kind == "rules":
            refs = payload.get("refs") or []
            return Activity(kind="rule", title=f"Áp dụng {len(refs)} rule: {', '.join(refs[:8])}", fields={"refs": refs})
        if kind == "hook":
            name, file, code = payload.get("name"), payload.get("file"), payload.get("exit")
            if payload.get("warning"):
                title = f"🪝 {name}: không chạy được ở {file} ({_one_line(str(payload['warning']), 100)})"
                return Activity(kind="hook", title=title, status="error", fields=payload)
            title = f"🪝 {name}: " + (f"sạch ở {file}" if code == 0 else f"báo lỗi ở {file}")
            return Activity(kind="hook", title=title, status="ok" if code == 0 else "error", fields=payload)
        if kind == "deviation":
            return Activity(kind="deviation", title=f"Lệch plan: {_one_line(str(payload.get('what', '')), 160)}", fields=payload)
        if kind == "stage":
            return Activity(kind="stage", title=f"Giai đoạn: {payload.get('from') or '-'} → {payload.get('to')}", fields=payload)
        if kind == "turn":
            usage = payload.get("usage") or {}
            tokens = sum(int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"))
            status = str(payload.get("status"))
            return Activity(
                kind="usage",
                title=f"{TURN_END.get(status, f'Kết thúc lượt ({status})')} · {tokens / 1000:.1f}k tok"
                + (f" · ${payload['cost_usd']:.3f}" if payload.get("cost_usd") else "")
                + (f" · {usage['model']}" if usage.get("model") else "")
                + (f" · {payload['effort']}" if payload.get("effort") else ""),
                status="error" if status in ("error", "max_turns") else "ok",
                fields={"tokens": tokens, "status": status, "model": usage.get("model") or "", "effort": payload.get("effort") or ""},
            )
        if kind == "retry":
            return Activity(
                kind="health",
                title=retry_title(  # retries before SI-38 had no kind: they were all start-up failures
                    payload.get("kind") or "runtime_start", str(payload.get("runtime") or "AI"), int(payload.get("attempt") or 0), int(payload.get("of") or 0), float(payload.get("delay_s") or 0)
                ),
                status="error",
                fields={"attempt": payload.get("attempt"), "delay_s": payload.get("delay_s"), "kind": payload.get("kind")},
            )
        if kind == "health":
            return Activity(kind="health", title=str(payload.get("title") or payload.get("state")), status="error", fields=payload)
        if kind == "context":  # how full the stage session is (AO-35)
            return Activity(kind="narration", title=str(payload.get("title") or ""), status="error" if payload.get("fresh") else "ok", fields=payload)
        if kind in ("tools", "rules_size"):  # what the stage's tools (AO-29) and team rules (AO-48) cost in context
            return Activity(kind="narration", title=str(payload.get("title") or ""), fields=payload)
        if kind == "compacted":
            return Activity(kind="compacted", title="Gọn lại ngữ cảnh để làm tiếp")
        if kind == "change":
            return Activity(kind="narration", title="Yêu cầu vừa thay đổi")
        return None

    def _start(self, run_id: str, tool: str, args: dict[str, Any], call_id: Any) -> Activity | None:
        name = re.sub(r"^mcp__\w+?__", "", tool)
        activity = describe_call(name, args)
        if activity is None:
            return None
        # Without a call id no result event can be matched to it: show it as done, not as running forever.
        activity.status = "running" if call_id else "ok"
        activity.call_id = str(call_id) if call_id else None
        if call_id:
            self.calls.setdefault(run_id, {})[str(call_id)] = _Call(name, args, time.monotonic(), activity, utcnow())
        return activity

    def _end(self, run_id: str, payload: dict[str, Any]) -> Activity | None:
        call = self.calls.get(run_id, {}).pop(str(payload.get("id")), None)
        if call is None:
            if payload.get("error"):
                return Activity(kind="error", title="Lỗi: " + _one_line(str(payload.get("text", "")), 200), status="error")
            return None
        done = call.activity.model_copy(deep=True)
        done.status = "error" if payload.get("error") else "ok"
        seconds = time.monotonic() - call.started
        done.fields["duration_s"] = round(seconds, 1)
        text = str(payload.get("text") or "")
        if done.kind == "command":
            suffix = "lỗi" if payload.get("error") else "xong"
            done.title = f"{done.title} → {suffix} ({_duration(seconds)})"
            if payload.get("error"):
                last = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
                if last:
                    done.title += ": " + _one_line(last, 100)
            done.fields["output_tail"] = text[-600:]
        elif done.kind == "search" and not payload.get("error"):
            hits = _hits(text)
            if hits is not None:
                done.title += f" → {hits} kết quả"
                done.fields["hits"] = hits
        elif payload.get("error"):
            done.title += " → lỗi: " + _one_line(text, 160)
        if payload.get("error"):
            done.fields["error"] = _one_line(text, 300)  # a source that could not be read shows why (SI-39)
        return done


def _digest(*parts: str) -> str:
    import hashlib

    return hashlib.sha1("\x00".join(parts).encode("utf-8", "replace")).hexdigest()[:16]


def activity_of(tool: str) -> str | None:
    """read | search | source | edit | shell | office | quiet for a tool by its bare name; None when nothing knows it."""
    for kind, names in RUNTIME_TOOLS.items():
        if tool in names:
            return kind
    definition = tool_def(tool)
    return definition.activity if definition is not None else None


def describe_call(tool: str, args: dict[str, Any]) -> Activity | None:
    """The line of a tool call; it always names its tool (`fields.tool`: "đang chờ Grep", AO-16)."""
    activity = _describe(tool, args)
    if activity is not None:
        activity.fields.setdefault("tool", tool)
    return activity


# What the board says a ticket is doing, by the kind of its latest activity (AO-16 BR-3)
DOING = {
    "read": "đang đọc",
    "search": "đang tìm trong code",
    "source": "đang tra nguồn",
    "edit": "đang sửa file",
    "command": "đang chạy lệnh",
    "check": "office đang chạy check",
    "question": "đang hỏi người",
}
WRITING_TOOLS = {"doc_put", "dossier_update"}
TEST_COMMANDS = re.compile(
    r"(^|[\s;&|(])((uv run |py(thon)? -m |poetry run )?pytest|(npm|pnpm|yarn|bun)( run)? test|npx (jest|vitest)|node --test|go test|cargo test|mvn( -\S+)* test|gradlew? test|dotnet test)\b"
)


def doing(activity: dict[str, Any] | None, steps: list[dict[str, Any]]) -> str:
    """A short line of what a run is doing, never the raw pattern or command (AO-16 BR-3), with the step of its
    checklist being worked on while one is left (BR-4)."""
    kind = (activity or {}).get("kind")
    fields = (activity or {}).get("fields") or {}
    if kind == "command" and TEST_COMMANDS.search(str(fields.get("command") or "")):
        phrase = "đang chạy test"
    elif kind == "office" and fields.get("tool") in WRITING_TOOLS:
        phrase = "đang viết tài liệu"
    else:
        phrase = DOING.get(str(kind), "đang suy nghĩ")
    done = sum(1 for s in steps if s.get("done"))
    return phrase + (f" · bước {done + 1}/{len(steps)}" if done < len(steps) else "")


def _describe(tool: str, args: dict[str, Any]) -> Activity | None:
    kind = activity_of(tool)
    if kind == "quiet":  # shown through its own event (the steps of a stage)
        return None
    path = str(args.get("file_path") or args.get("path") or args.get("notebook_path") or "")
    if kind == "edit":
        added, removed = _line_delta(tool, args)
        old, new = str(args.get("old_string") or ""), str(args.get("new_string") or args.get("content") or "")
        return Activity(
            kind="edit",
            title=f"Sửa `{_short_path(path)}` +{added} −{removed}",
            # sig / undo let the watchdog tell "the same edit again" or "an edit undone" from many different edits
            fields={"path": path, "added": added, "removed": removed, "sig": _digest(old, new), "undo": _digest(new, old)},
        )
    if kind == "read":
        target = path or str(args.get("key") or args.get("name") or args.get("ticket") or args.get("id") or "")
        part = f"{args.get('offset') or ''}:{args.get('limit') or ''}"
        verb = {
            "doc_get": "Đọc tài liệu", "ticket_get": "Đọc ticket", "skill_read": "Đọc skill", "list_dir": "Xem thư mục", "stage_info": "Xem giai đoạn",
            "jira_issue": "Đọc Jira", "wiki_page": "Đọc trang Confluence",
        }.get(tool, "Đọc")
        fields = {"tool": tool, "path": target, "part": part}
        # which ticket, issue or page was read: the sources of a ticket are matched on them (SI-39)
        fields.update({k: str(args[k]) for k in ("ticket", "key", "id") if args.get(k)})
        return Activity(kind="read", title=f"{verb} `{_short_path(target)}`" if target else verb, fields=fields)
    if kind == "search":
        query = str(args.get("pattern") or args.get("query") or args.get("glob") or "")
        return Activity(kind="search", title=f"Tìm `{_one_line(query, 80)}`" + (f" trong `{_short_path(path)}`" if path else ""), fields={"tool": tool, "query": query})
    if kind == "source":
        target = str(args.get("url") or args.get("sql") or args.get("query") or args.get("topic") or args.get("service") or "")
        return Activity(kind="source", title=f"{tool}: {_one_line(target, 100)}", fields={"tool": tool, "target": target})
    if kind == "shell":
        command = str(args.get("command") or "")
        if READ_COMMANDS.match(command):
            return Activity(kind="read", title=f"`{_one_line(command, 90)}`", fields={"command": command})
        if SEARCH_COMMANDS.match(command):
            return Activity(kind="search", title=f"`{_one_line(command, 90)}`", fields={"command": command})
        return Activity(kind="command", title=f"`{_one_line(command, 90)}`", fields={"command": command})
    if tool in ("ask_human", "ask_user", "ask_colleague"):
        return Activity(kind="question", title=f"Hỏi: {_one_line(str(args.get('question', '')), 120)}")
    if tool in ("TodoWrite", "todo"):
        todos = args.get("todos") or []
        done = sum(1 for t in todos if isinstance(t, dict) and t.get("status") == "completed")
        return Activity(kind="step", title=f"Danh sách việc {done}/{len(todos)}")
    if tool == "dossier_update":
        return Activity(kind="office", title=f"Cập nhật dossier: {args.get('section')}", fields={"section": args.get("section")})
    if tool == "doc_put":
        return Activity(kind="office", title=f"Viết tài liệu `{args.get('key')}`", fields={"key": args.get("key")})
    if tool == "stage_complete":
        return Activity(kind="stage", title="Nộp giai đoạn để kiểm tra", fields={})
    if tool == "StructuredOutput" and isinstance(args.get("findings"), list):
        # the reviewer's answer: shown by what it found, not by the name of the tool (it looked empty)
        new = [f for f in args["findings"] if isinstance(f, dict)]
        sev = ", ".join(f"{n} {s}" for s in ("high", "medium", "low") if (n := sum(1 for f in new if f.get("severity") == s)))
        prev = [f for f in args.get("previous") or [] if isinstance(f, dict)]
        fixed = sum(1 for f in prev if f.get("status") == "resolved")
        parts = [f"{len(new)} lỗi mới" + (f" ({sev})" if sev else "")]
        if prev:
            parts.append(f"{fixed}/{len(prev)} lỗi cũ đã sửa")
        return Activity(kind="office", title="Kết quả review: " + " · ".join(parts), fields={"tool": tool, "findings": len(new)})
    if tool == "stage_reopen":
        return Activity(kind="stage", title=f"Quay lại giai đoạn {args.get('stage')}", fields={"to": args.get("stage")})
    from mimions.core.activity import describe_tool

    return Activity(kind="office", title=describe_tool(tool, args), fields={"tool": tool})


def _line_delta(tool: str, args: dict[str, Any]) -> tuple[int, int]:
    if tool == "Write":
        return _lines(args.get("content")), 0
    if tool == "Edit":
        return _lines(args.get("new_string")), _lines(args.get("old_string"))
    if tool == "MultiEdit":
        edits = args.get("edits") or []
        return sum(_lines(e.get("new_string")) for e in edits), sum(_lines(e.get("old_string")) for e in edits)
    return 0, 0


def _lines(text: Any) -> int:
    return len(str(text).splitlines()) if text else 0


def _hits(text: str) -> int | None:
    m = re.match(r"^\s*Found (\d+)", text)
    if m:
        return int(m.group(1))
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or text.startswith("No "):
        return 0
    return len(lines)


def _short_path(path: str, keep: int = 3) -> str:
    parts = re.split(r"[\\/]+", path.strip())
    return "/".join(parts[-keep:]) if len(parts) > keep else path


def _duration(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 90 else f"{seconds / 60:.1f} phút"


def _one_line(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")
