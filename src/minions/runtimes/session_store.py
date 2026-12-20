"""The SDK's session store backed by the office database: every Claude transcript line is mirrored into
`session_entries`, and a resume loads it from there. A session then survives a restart of the host, a new container or
a different working directory: the SDK materialises the transcript before the CLI starts.

Keyed by the session id (a UUID) alone. The SDK's `project_key` is derived from the working directory, and a chat whose
folder moved is still the same conversation, so it is not part of the key.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from minions.domain.ids import utcnow
from minions.store import Database


class DbSessionStore:
    """Duck-typed `claude_agent_sdk.SessionStore` (append, load, list_sessions, delete, list_subkeys)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def append(self, key: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        now = utcnow()
        async with self.db.tx() as tx:
            for entry in entries:
                await tx.execute(
                    "INSERT OR IGNORE INTO session_entries(session_id, subpath, uuid, entry_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (key["session_id"], key.get("subpath") or "", entry.get("uuid") or None, json.dumps(entry, ensure_ascii=False), now),
                )

    async def load(self, key: dict[str, Any]) -> list[dict[str, Any]] | None:
        rows = await self.db.fetchall(
            "SELECT entry_json FROM session_entries WHERE session_id = ? AND subpath = ? ORDER BY seq", (key["session_id"], key.get("subpath") or "")
        )
        return [json.loads(r["entry_json"]) for r in rows] or None

    async def list_sessions(self, project_key: str) -> list[dict[str, Any]]:
        rows = await self.db.fetchall("SELECT session_id, MAX(created_at) AS at FROM session_entries WHERE subpath = '' GROUP BY session_id")
        return [{"session_id": r["session_id"], "mtime": _epoch_ms(r["at"])} for r in rows]

    async def list_subkeys(self, key: dict[str, Any]) -> list[str]:
        rows = await self.db.fetchall("SELECT DISTINCT subpath FROM session_entries WHERE session_id = ? AND subpath <> ''", (key["session_id"],))
        return [r["subpath"] for r in rows]

    async def delete(self, key: dict[str, Any]) -> None:
        if key.get("subpath"):
            await self.db.execute("DELETE FROM session_entries WHERE session_id = ? AND subpath = ?", (key["session_id"], key["subpath"]))
        else:
            await self.db.execute("DELETE FROM session_entries WHERE session_id = ?", (key["session_id"],))

    async def prune(self, older_than_days: float = 1.0) -> int:
        """Drop the transcripts no saved session refers to any more (a newer session took their key, or the ticket's
        stage moved on), once they have been quiet for a while. Run at start-up, before any turn."""
        cutoff = (datetime.now(UTC) - timedelta(days=older_than_days)).isoformat()
        async with self.db.tx() as tx:
            cur = await tx.execute(
                "DELETE FROM session_entries WHERE session_id NOT IN (SELECT session_id FROM sessions) "
                "AND session_id IN (SELECT session_id FROM session_entries GROUP BY session_id HAVING MAX(created_at) < ?)",
                (cutoff,),
            )
            return cur.rowcount or 0

    async def has(self, session_id: str) -> bool:
        return await self.db.fetchone("SELECT 1 FROM session_entries WHERE session_id = ? AND subpath = '' LIMIT 1", (session_id,)) is not None


def _epoch_ms(iso: str | None) -> int:
    if not iso:
        return 0
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
