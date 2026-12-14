"""Personal tokens for the office as an MCP server (web/mcp_api.py): one per IDE of a person.

A token is shown once, when it is created. The office keeps its SHA-256 only, so a copy of the database gives no
working token. A token carries the name of the person it was made for (`user_id`), which the audit records; it reads
what the team reads.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from mimions.domain.errors import NotFound, OfficeError
from mimions.domain.ids import new_id, utcnow

if TYPE_CHECKING:
    from mimions.app import Office

PREFIX = "aomcp_"
SELECT = "SELECT id, user_id, name, team_id, created_at, last_used_at, revoked_at FROM mcp_tokens"  # never the hash


class McpTokenError(OfficeError):
    code = 422


class McpToken(BaseModel):
    """A token as the office knows it: everything but the value."""

    id: str
    user_id: str
    name: str = ""
    team_id: str | None = None
    created_at: str = ""
    last_used_at: str | None = None
    revoked_at: str | None = None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token(row: dict[str, Any]) -> McpToken:
    return McpToken(**{k: row.get(k) for k in McpToken.model_fields})


class McpTokenService:
    def __init__(self, office: Office) -> None:
        self.office = office

    async def create(self, person: str, name: str = "", team_id: str | None = None) -> tuple[McpToken, str]:
        """A new token for a person (their name). The value is returned here and nowhere else."""
        office = self.office
        person = person.strip()[:60]
        if not person:
            raise McpTokenError("Cần tên người dùng token")
        if team_id:
            team_id = (await office.teams.get_team(team_id)).id
        value = PREFIX + secrets.token_urlsafe(32)
        office.redact.register(value)
        token = McpToken(id=new_id("mcp"), user_id=await self._row_of(person), name=name.strip()[:80] or "IDE", team_id=team_id or None, created_at=utcnow())
        await office.db.execute(
            "INSERT INTO mcp_tokens(id, user_id, name, token_hash, team_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (token.id, token.user_id, token.name, _hash(value), token.team_id, token.created_at),
        )
        await office.audit.record("mcp:token", "created", target=token.id, detail={"user": person, "name": token.name, "team": token.team_id})
        return token, value

    async def _row_of(self, person: str) -> str:
        """The id of the person's row in `users`, which the token table still points at; made from the name if none."""
        db = self.office.db
        row = await db.fetchone("SELECT id FROM users WHERE name = ? COLLATE NOCASE OR id = ? LIMIT 1", (person, person))
        if row:
            return row["id"]
        await db.execute("INSERT INTO users(id, name, created_at) VALUES (?, ?, ?)", (person, person, utcnow()))
        return person

    async def list(self, user_id: str | None = None) -> list[McpToken]:
        if user_id is None:
            rows = await self.office.db.fetchall(SELECT + " ORDER BY created_at DESC, id")
        else:
            rows = await self.office.db.fetchall(SELECT + " WHERE user_id = ? ORDER BY created_at DESC, id", (user_id,))
        return [_token(r) for r in rows]

    async def revoke(self, token_id: str) -> McpToken:
        """Stop a token for good. Revoking it again changes nothing."""
        office = self.office
        row = await office.db.fetchone(SELECT + " WHERE id = ?", (token_id,))
        if row is None:
            raise NotFound(f"Không có token {token_id}")
        if row["revoked_at"] is None:
            row["revoked_at"] = utcnow()
            await office.db.execute("UPDATE mcp_tokens SET revoked_at = ? WHERE id = ?", (row["revoked_at"], token_id))
            await office.audit.record("mcp:token", "revoked", target=token_id, detail={"user": row["user_id"]})
        return _token(row)

    async def resolve(self, token: str) -> tuple[str, str | None] | None:
        """Whose token this is (their name) and the team it is tied to. None for a value the office never issued or a
        revoked token. The value is looked up by its hash and never compared as text."""
        if not token or not token.startswith(PREFIX):
            return None
        office = self.office
        digest = _hash(token)
        row = await office.db.fetchone("SELECT id, user_id, team_id, token_hash, revoked_at FROM mcp_tokens WHERE token_hash = ?", (digest,))
        if row is None or not hmac.compare_digest(str(row["token_hash"]), digest) or row["revoked_at"] is not None:
            return None
        office.redact.register(token)  # after a restart the office no longer knows the value: keep it out of logs again
        await office.db.execute("UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?", (utcnow(), row["id"]))
        return await office.teams.name_of(str(row["user_id"])), row["team_id"]
