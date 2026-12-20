"""Follow what the AI does, live, in a terminal: `python -m mimions.cli_watch [AO-13 ...] [--home DIR] [--back N]`.

Reads the run events of the office database (read-only, beside a running office) and prints every tool call with its
input, its result, what the AI says, the office checks and the retries. No ticket key: every ticket and chat.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from mimions.domain.usage import cost_text, usage_text

WIDTH = 220


def _short(value: Any, width: int = WIDTH) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text[:width] + ("…" if len(text) > width else "")


def line(kind: str, p: dict[str, Any]) -> str | None:
    """One printed line for a run event; None for the events not worth a line."""
    if kind == "tool_use":
        return f"→ {p.get('tool')}  {_short(p.get('input', {}))}"
    if kind == "tool_result":
        return f"  {'✗' if p.get('error') else '✓'} {_short(p.get('text', ''), 160)}"
    if kind == "text":
        return f"AI: {_short(p.get('text', ''), 400)}"
    if kind == "check_start":
        return f"⏳ office chạy check {p.get('id')} ({p.get('n')}/{p.get('of')})"
    if kind == "check":
        return f"{'✓' if p.get('status') == 'passed' else '•' if p.get('status') == 'skipped' else '✗'} check {p.get('id')}: {p.get('status')} — {_short(p.get('summary', ''), 200)}"
    if kind == "retry":
        return f"↻ thử lại {p.get('attempt')}/{p.get('of')} sau {p.get('delay_s')}s: {_short(p.get('error', ''), 160)}"
    if kind == "turn":
        usage = p.get("usage") or {}
        return f"■ kết thúc lượt ({p.get('status')}) · {usage_text(usage)} · {cost_text(usage, p.get('cost_usd'))}" + (f" · lỗi: {_short(p['error'], 160)}" if p.get("error") else "")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mimions.cli_watch", description="Follow what the AI does, live.")
    ap.add_argument("tickets", nargs="*", help="ticket keys (AO-13 …); none = everything")
    ap.add_argument("--home", default=str(Path.home() / ".mimions"), help="the office data dir")
    ap.add_argument("--back", type=int, default=15, help="how many past events to print first")
    ap.add_argument("--thinking", action="store_true", help="also print the AI's thinking")
    args = ap.parse_args(argv)
    db = Path(args.home) / "office.db"
    if not db.exists():
        print(f"Không thấy {db}", file=sys.stderr)
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
    keys = [k.upper() for k in args.tickets]
    where = f" AND t.key IN ({','.join('?' * len(keys))})" if keys else ""
    sql = (
        "SELECT e.id, e.created_at, COALESCE(t.key, 'chat'), e.kind, e.payload_json FROM run_events e "
        "JOIN runs r ON r.id = e.run_id LEFT JOIN tickets t ON t.id = r.ticket_id WHERE e.id > ?" + where + " ORDER BY e.id"
    )
    newest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM run_events").fetchone()[0]
    past = conn.execute(sql.replace("e.id > ?", "e.id <= ?").replace("ORDER BY e.id", "ORDER BY e.id DESC LIMIT ?"), (newest, *keys, args.back)).fetchall()
    last = newest
    try:
        rows = list(reversed(past))
        while True:
            for event_id, at, key, kind, payload in rows:
                last = max(last, event_id)
                p = json.loads(payload or "{}")
                text = f"💭 {_short(p.get('text', ''), 300)}" if kind == "thinking" and args.thinking else line(kind, p)
                if text:
                    print(f"{at[11:19]} {key:<6} {text}", flush=True)
            time.sleep(1)
            rows = conn.execute(sql, (last, *keys)).fetchall()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
