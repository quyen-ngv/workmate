"""The team (its settings) and the names of the people who act. Anyone may approve anything.

One team. The office works as a single team: the first team (oldest) is THE team, created on first need ("Team") when
there is none. Anything that names no team (a ticket, a repository, a chat) belongs to it, so a
gate or a knowledge item never goes missing because nobody picked a team. Teams made earlier stay readable.
"""

from __future__ import annotations

from typing import Any

from minions.core.events import EventBus
from minions.domain.errors import Conflict, NotFound, OfficeError
from minions.domain.ids import new_id, utcnow
from minions.domain.stage import GatePolicy, StageTemplate, default_gates, default_templates
from minions.domain.team import LOCAL_OWNER_ID, Team, TeamSettings
from minions.domain.work import Ticket
from minions.services.docflow import pack_gates, pack_templates
from minions.store import Database

DEFAULT_TEAM_NAME = "Team"


class TeamError(OfficeError):
    code = 422


class TeamService:
    def __init__(self, db: Database, bus: EventBus) -> None:
        self.db = db
        self.bus = bus
        self.pack_of: Any = None  # ticket → the standard pack it follows (set by the office: DocService.pack_of)
        self._default: str | None = None  # id of THE team, once known

    # ---- the team ---------------------------------------------------------------------------------

    async def default_team_id(self, *, create: bool = False) -> str | None:
        """The team everything belongs to: the oldest one. None when there is none yet, unless `create`."""
        if self._default and await self.db.fetchone("SELECT 1 FROM teams WHERE id = ?", (self._default,)):
            return self._default
        row = await self.db.fetchone("SELECT id FROM teams ORDER BY created_at, rowid LIMIT 1")
        if row is None and create:
            return (await self.create_team(DEFAULT_TEAM_NAME)).id
        self._default = str(row["id"]) if row else None
        return self._default

    async def team_of(self, ticket: Ticket | None) -> str | None:
        """The team a ticket belongs to: its own, else THE team."""
        return (ticket.team_id if ticket is not None and ticket.team_id else None) or await self.default_team_id()

    async def adopt_orphans(self) -> int:
        """Tickets and repositories saved without a team belong to THE team (when there is one). Returns how many tickets."""
        team_id = await self.default_team_id()
        if team_id is None:
            return 0
        cur = await self.db.execute("UPDATE tickets SET team_id = ? WHERE team_id IS NULL", (team_id,))
        await self.db.execute(
            "UPDATE projects SET config_json = json_set(config_json, '$.team_id', ?) "
            "WHERE json_extract(config_json, '$.team_id') IS NULL AND COALESCE(json_extract(config_json, '$.is_default'), 0) = 0",
            (team_id,),
        )
        return int(cur.rowcount or 0)

    # ---- people: just names ----------------------------------------------------------------------

    async def name_of(self, by: str | None) -> str:
        """The name to show for who did something: the local owner is "Owner"; an id of a person registered before
        people were dropped still reads as their name, so old history stays readable; anything else is the name itself."""
        if not by or by == LOCAL_OWNER_ID:
            return "Owner"
        row = await self.db.fetchone("SELECT name FROM users WHERE id = ?", (by,))
        return str(row["name"]) if row else by

    # ---- teams ------------------------------------------------------------------------------------

    async def create_team(
        self, name: str, *, jira_project_key: str | None = None, confluence_space: str | None = None, settings: TeamSettings | None = None
    ) -> Team:
        name = name.strip()
        if not name:
            raise TeamError("Cần tên team")
        if await self.db.fetchone("SELECT 1 FROM teams WHERE name = ?", (name,)):
            raise Conflict(f"Team '{name}' đã tồn tại")
        team = Team(
            id=new_id("team"),
            name=name,
            jira_project_key=(jira_project_key or "").strip().upper() or None,
            confluence_space=confluence_space,
            settings=settings or TeamSettings(),
            created_at=utcnow(),
        )
        await self.db.execute(
            "INSERT INTO teams(id, name, jira_project_key, confluence_space, settings_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (team.id, team.name, team.jira_project_key, team.confluence_space, team.settings.model_dump_json(), team.created_at),
        )
        self._default = self._default or team.id  # the first team made is THE team (an older one was found at start)
        self.bus.publish("people.changed")
        return team

    async def update_team(self, team: Team) -> Team:
        await self.db.execute(
            "UPDATE teams SET name = ?, jira_project_key = ?, confluence_space = ?, confluence_parent_id = ?, settings_json = ? WHERE id = ?",
            (team.name, team.jira_project_key, team.confluence_space, team.confluence_parent_id, team.settings.model_dump_json(), team.id),
        )
        self.bus.publish("people.changed")
        return await self.get_team(team.id)

    async def get_team(self, ref: str) -> Team:
        row = await self.db.fetchone("SELECT * FROM teams WHERE id = ? OR name = ? COLLATE NOCASE", (ref, ref))
        if not row:
            raise NotFound(f"Team {ref} không tồn tại")
        return _team(row)

    async def list_teams(self) -> list[Team]:
        return [_team(r) for r in await self.db.fetchall("SELECT * FROM teams ORDER BY name COLLATE NOCASE")]

    async def template(self, ticket: Ticket) -> StageTemplate | None:
        name = ticket.stage_template
        if not name:
            return None
        team_id = await self.team_of(ticket)
        if team_id:
            team = await self.get_team(team_id)
            if name in team.settings.stage_templates:
                return team.settings.stage_templates[name]
        return default_templates().get(name) or pack_templates(self.pack_of(ticket) if self.pack_of else None).get(name)

    async def gate_policy(self, ticket: Ticket | None, gate: str) -> GatePolicy:
        """How a gate resolves (by a card, or by an outside event). Anyone may approve it."""
        return default_gates().get(gate) or pack_gates(self.pack_of(ticket) if self.pack_of else None).get(gate) or GatePolicy()

def _team(row: dict[str, Any]) -> Team:
    return Team(
        id=row["id"],
        name=row["name"],
        jira_project_key=row.get("jira_project_key"),
        confluence_space=row.get("confluence_space"),
        confluence_parent_id=row.get("confluence_parent_id"),
        # "stored": entries of `mcp_servers` written in the old free shape still load (domain/team.py McpServer.from_stored)
        settings=TeamSettings.model_validate_json(row.get("settings_json") or "{}", context={"stored": True}),
        created_at=row.get("created_at") or "",
    )
