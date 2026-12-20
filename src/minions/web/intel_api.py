"""JSON API for connections (accounts on outside systems), the document standard and the code index."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from minions.app import Office
from minions.doccore import PackError
from minions.domain.errors import OfficeError
from minions.ports.connection import ConnectionSpec, ConnectorError

HOOKS = "/hooks/"

ERROR_STATUS = {"auth": 401, "forbidden": 403, "not_found": 404, "rate_limited": 429, "network": 502, "invalid": 422, "unconfigured": 409}


class ConnectionBody(BaseModel):
    id: str
    use: str
    scope: str = "office"
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    write: bool = False
    description: str = ""
    secret_ref: str | None = None
    # Only ever sent to the office, never returned: stored in <data_dir>/secrets/. None = keep what is there.
    secret: dict[str, str] | None = None


class AllowedToolsBody(BaseModel):
    allowed_tools: list[str] = Field(default_factory=list, max_length=100)


class DocPackBody(BaseModel):
    name: str  # the pack to change or create (never "default")
    base: str | None = None  # when it is created: the pack it extends
    templates: dict[str, str] = Field(default_factory=dict)  # document type → template text
    instructions: dict[str, str] = Field(default_factory=dict)  # instruction block → text
    reviews: dict[str, list[str]] = Field(default_factory=dict)  # review id → criteria
    yaml: str | None = None  # the whole pack.yaml (advanced)


class DocProfileBody(BaseModel):
    scope: str = "office"  # office | team:<id> | project:<id> | ticket:<key>
    pack: str | None = None
    rules: dict[str, str] = Field(default_factory=dict)  # rule id → error | warn | off


def register(app: FastAPI, office: Office) -> None:
    def fail(exc: ConnectorError) -> HTTPException:
        return HTTPException(ERROR_STATUS.get(exc.kind, 400), str(exc))

    # ---- the document standard, layer by layer ---------------------------------------------------------------

    @app.get("/api/doc-profile")
    async def doc_profile(scope: str = "office") -> dict[str, Any]:
        """What one layer (office, a team, a project, an epic) changes of the document standard, what it inherits,
        and the rules of the pack the layers give together."""
        try:
            return await office.docs.profile_view(scope)
        except OfficeError as exc:
            raise HTTPException(exc.code if exc.code in (400, 404) else 400, str(exc)) from exc

    @app.put("/api/doc-profile")
    async def save_doc_profile(body: DocProfileBody) -> dict[str, Any]:
        """Set (or, with nothing in it, remove) a layer. Refused with every problem named when the pack does not load
        or a rule does not exist; what was in use stays."""
        try:
            await office.docs.save_profile(body.scope, {"pack": body.pack or None, "rules": body.rules})
            return await office.docs.profile_view(body.scope)
        except OfficeError as exc:
            raise HTTPException(exc.code if exc.code in (400, 404) else 400, str(exc)) from exc

    @app.get("/api/doc-pack")
    async def doc_pack(name: str = "default") -> dict[str, Any]:
        """A standard pack as people read it: templates, the AI's instructions, review criteria, rules, its pack.yaml."""
        from minions.services import packedit

        try:
            return packedit.view(name, office.settings.data_dir)
        except PackError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.put("/api/doc-pack")
    async def save_doc_pack(body: DocPackBody) -> dict[str, Any]:
        """Create a pack of the unit's own (extending the one in use) or change it; refused, nothing changed, when the
        result does not load."""
        from minions.services import packedit

        try:
            packedit.save(body.name.strip(), office.settings.data_dir, base=body.base, templates=body.templates,
                          instructions=body.instructions, reviews=body.reviews, yaml_text=body.yaml)
        except PackError as exc:
            raise HTTPException(400, str(exc)) from exc
        await office.audit.record("doc:pack", "saved", target=body.name, detail={"templates": sorted(body.templates), "instructions": sorted(body.instructions), "yaml": body.yaml is not None})
        office.bus.publish("doc.profile", scope="pack:" + body.name)
        return packedit.view(body.name.strip(), office.settings.data_dir)

    # ---- connections -------------------------------------------------------------------------------------------

    @app.get("/api/connections")
    async def connections() -> list[dict[str, Any]]:
        """Every adapter the office knows, connected or not, with its connections. No secret is ever in the answer."""
        return await office.connections.overview()

    @app.get("/api/connections/local")
    async def local_connections() -> list[dict[str, Any]]:
        """LLM servers running on this machine that no connection uses yet (AO-101 AC-7); [] when none answers."""
        return await office.local_models.suggestions()

    @app.post("/api/connections")
    async def save_connection(body: ConnectionBody) -> dict[str, Any]:
        spec = ConnectionSpec(id=body.id.strip(), use=body.use, scope=body.scope, config=body.config, enabled=body.enabled, write=body.write,
                              description=body.description, secret_ref=body.secret_ref)
        previous = await office.connections.get(spec.id)
        if spec.secret_ref is None and previous is not None:
            spec = spec.model_copy(update={"secret_ref": previous.secret_ref})
        secret = {k: v for k, v in (body.secret or {}).items() if v} or None
        try:
            saved = await office.connections.save(spec, secret=secret)
        except ConnectorError as exc:
            raise fail(exc) from exc
        return saved.model_dump()

    @app.post("/api/connections/{connection_id}/test")
    async def test_connection(connection_id: str) -> dict[str, Any]:
        if await office.connections.get(connection_id) is None:
            raise HTTPException(404, f"không có kết nối '{connection_id}'")
        return (await office.connections.health(connection_id)).model_dump()

    @app.post("/api/connections/{connection_id}/tools")
    async def connection_tools(connection_id: str) -> dict[str, Any]:
        """An MCP connection's tools (the server is asked), with those that run without asking."""
        from minions.adapters import registry
        from minions.domain.team import MCP_DEFAULT_ALLOWED

        spec = await office.connections.get(connection_id)
        if spec is None or spec.use != "mcp":
            raise HTTPException(404, f"không có kết nối MCP '{connection_id}'")
        try:
            tools = await (await office.connections.adapter(connection_id)).list_tools()
        except ConnectorError as exc:
            raise fail(exc) from exc
        config = registry.validate(spec)
        return {"tools": tools, "allowed_tools": list(getattr(config, "allowed_tools", [])), "suggested": list(MCP_DEFAULT_ALLOWED)}

    @app.put("/api/connections/{connection_id}/allowed-tools")
    async def connection_allowed_tools(connection_id: str, body: AllowedToolsBody) -> dict[str, Any]:
        spec = await office.connections.get(connection_id)
        if spec is None or spec.use != "mcp":
            raise HTTPException(404, f"không có kết nối MCP '{connection_id}'")
        try:
            saved = await office.connections.save(spec.model_copy(update={"config": {**spec.config, "allowed_tools": body.allowed_tools}}))
        except ConnectorError as exc:
            raise fail(exc) from exc
        return saved.model_dump()

    @app.delete("/api/connections/{connection_id}")
    async def remove_connection(connection_id: str) -> dict[str, Any]:
        await office.connections.remove(connection_id)
        return {"removed": connection_id}

    # ---- events pushed by code hosts ---------------------------------------------------------------------------

    @app.post(HOOKS + "{connection_id}")
    async def hook(connection_id: str, request: Request) -> dict[str, Any]:
        """A delivery from a code host. The connection's webhook secret signs it; anything else is refused without
        saying why."""
        received = await office.webhooks.receive(connection_id, dict(request.headers), await request.body())
        if received is None:
            raise HTTPException(401, "refused")
        return {"ok": True, "kind": received["kind"]}

    @app.get("/api/hooks")
    async def hooks() -> list[dict[str, Any]]:
        return await office.webhooks.recent()

    # ---- code index --------------------------------------------------------------------------------------------

    async def repos_of(team: str) -> list[Any]:
        team_id = None if team in ("", "-", "all") else (await office.teams.get_team(team)).id
        return await office.codeintel.repos(team_id=team_id)

    @app.get("/api/index")
    async def index_state(team: str = "") -> list[dict[str, Any]]:
        return [s.model_dump() for s in await office.codeintel.status(await repos_of(team))]

    @app.post("/api/index/refresh")
    async def index_refresh(team: str = "") -> list[dict[str, Any]]:
        """Bring the index of the team's repositories up to their main branch (only changed files are read again)."""
        return [s.model_dump() for s in await office.codeintel.ensure(await repos_of(team))]
