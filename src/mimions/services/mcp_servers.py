"""Outside MCP servers attached to a team's AI: the typed config lives in the team's settings, the secret values in
`<data_dir>/secrets/mcp-<team id>-<server>.json`. No API and no run event ever carries a secret value; the runtimes get
them only inside the resolved config of a run.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from mimions.domain.errors import NotFound, OfficeError
from mimions.domain.team import MCP_NAME_RE, MCP_RESERVED_NAMES, McpServer, Team, check_mcp_name, mcp_unattended, secret_looking, validation_text

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)

MASKED = "•••"
KEEP = MASKED  # a secret already stored, as the form shows it: sent back unchanged, the stored value is kept
TEST_TIMEOUT_S = 30
MAX_TOOL_PAGES = 20


class McpServerError(OfficeError):
    code = 422


@dataclass
class Resolved:
    """What one run gets: the servers in the shape the runtimes accept (secrets merged in), the tools that run
    unattended per server, and one plain line for every server that was left out."""

    servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    allowed: dict[str, list[str]] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)


class McpServerService:
    def __init__(self, office: Office) -> None:
        self.office = office

    # ---- secrets ---------------------------------------------------------------------------------------------

    def secret_path(self, team_id: str, name: str) -> Path:
        return self.office.settings.data_dir / "secrets" / f"mcp-{team_id}-{name}.json"

    def _secrets(self, team_id: str, name: str) -> dict[str, str]:
        if not MCP_NAME_RE.match(name):
            return {}  # an old entry under a free name never had a secret file
        try:
            data = json.loads(self.secret_path(team_id, name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        values = {str(k): v for k, v in data.items() if isinstance(v, str) and v} if isinstance(data, dict) else {}
        for value in values.values():
            self._register(value)
        return values

    def _register(self, value: str) -> None:
        self.office.redact.register(value)
        scheme, _, rest = value.strip().partition(" ")
        if rest and scheme.lower() in ("bearer", "basic", "token"):
            self.office.redact.register(rest.strip())  # "Bearer <token>": the token alone must be masked too

    # ---- reading ---------------------------------------------------------------------------------------------

    def _missing(self, team: Team, name: str, server: McpServer) -> list[str]:
        stored = self._secrets(team.id, name)
        return [n for n in (server.secret_env if server.type == "stdio" else server.secret_headers) if not stored.get(n)]

    def _state(self, team: Team, name: str, server: McpServer) -> tuple[str, str]:
        """(state, why) of a server: on | off | missing_secret | invalid."""
        if server.invalid:
            return "invalid", f"cấu hình cũ không dùng được ({server.invalid})"
        if server.disabled:
            return "off", "đang tắt"
        missing = self._missing(team, name, server)
        if missing:
            return "missing_secret", f"thiếu bí mật {', '.join(missing)}"
        return "on", ""

    def list(self, team: Team) -> list[dict[str, Any]]:
        """The team's servers for a screen: no secret value, only which secret names are set."""
        out = []
        for name, server in team.settings.mcp_servers.items():
            stored = self._secrets(team.id, name)
            state, why = self._state(team, name, server)
            view = server.model_dump()
            if server.legacy_inline_secret:  # an old entry: its inline secrets are never shown
                for part in ("env", "headers"):
                    view[part] = {k: MASKED if secret_looking(k, v) else v for k, v in view[part].items()}
            view["secret_env"] = {n: bool(stored.get(n)) for n in server.secret_env}
            view["secret_headers"] = {n: bool(stored.get(n)) for n in server.secret_headers}
            out.append({"name": name, **view, "state": state, "reason": why})
        return out

    def resolved(self, team: Team) -> Resolved:
        result = Resolved()
        for name, server in team.settings.mcp_servers.items():
            state, why = self._state(team, name, server)
            if state == "off":
                continue  # switched off by a person: nothing to report
            if state != "on":
                result.skipped.append(f"MCP '{name}' bỏ qua: {why}")
                continue
            result.servers[name] = self._runtime_entry(team, name, server)
            result.allowed[name] = list(server.allowed_tools)
        return result

    def allowed(self, team: Team) -> dict[str, list[str]]:
        """Server → the globs of its tools that run without asking (what the gate of a run is handed)."""
        return self.resolved(team).allowed

    async def for_run(self, team: Team | None, scope: Any = None) -> Resolved:
        """Every MCP server a run gets: the enabled `mcp` connections within its scope (Cài đặt › Kết nối) and those
        still kept in the team's settings. A connection whose secret is missing is left out with one plain line."""
        from mimions.adapters import registry
        from mimions.adapters.generic.mcp import GenericMcpConfig, runtime_entry
        from mimions.ports.connection import ConnectorError

        result = self.resolved(team) if team is not None else Resolved()
        for spec in await self.office.connections.candidates(None, scope):
            if spec.use != "mcp" or spec.id in result.servers:
                continue
            try:
                config = registry.validate(spec)
                adapter = await self.office.connections.adapter(spec.id)
            except ConnectorError as exc:
                result.skipped.append(f"MCP '{spec.id}' bỏ qua: {exc}")
                continue
            if adapter.blocked is not None:
                result.skipped.append(f"MCP '{spec.id}' bỏ qua: {adapter.blocked}")
                continue
            assert isinstance(config, GenericMcpConfig)
            secret = self.office.connections.secret(spec)
            for value in secret.values():
                if value:
                    self._register(value)  # env names such as GITHUB_TOKEN are not the store's usual names
            result.servers[spec.id] = runtime_entry(config, secret)
            result.allowed[spec.id] = list(config.allowed_tools)
        return result

    async def move_to_connections(self) -> list[str]:
        """Once, at start: the servers kept in a team's settings become `mcp` connections (one place for every outside
        system), their secrets moved along. One that cannot be moved stays where it is and keeps working."""
        from mimions.ports.connection import ConnectionSpec, ConnectorError

        moved: list[str] = []
        for team in await self.office.teams.list_teams():
            for name, server in list(team.settings.mcp_servers.items()):
                if server.invalid or len(server.secret_headers) > 1:
                    continue  # nothing runnable, or more than one secret header (a connection carries one token)
                stored = self._secrets(team.id, name)
                if server.type == "stdio":
                    secret = {n: stored[n] for n in server.secret_env if stored.get(n)}
                    config: dict[str, Any] = {"server": {"type": "stdio", "command": server.command, "args": list(server.args), "env": dict(server.env)},
                                              "secret_env": {n: n for n in server.secret_env}}
                else:
                    secret, config = {}, {"server": {"type": server.type, "url": server.url, "headers": dict(server.headers)}}
                    if server.secret_headers:
                        header = server.secret_headers[0]
                        value = stored.get(header, "")
                        bearer = header.lower() == "authorization" and value.lower().startswith("bearer ")
                        config.update(auth="bearer" if bearer else "header", auth_header="" if bearer else header)
                        if value:
                            secret["token"] = value[7:].strip() if bearer else value
                config["allowed_tools"] = list(server.allowed_tools)
                if server.timeout_s:
                    config["timeout_s"] = server.timeout_s
                cid = name if await self.office.connections.get(name) is None else f"{name}-mcp"
                try:
                    await self.office.connections.save(ConnectionSpec(id=cid, use="mcp", config=config, enabled=not server.disabled), secret=secret or None)
                except (ConnectorError, ValueError) as exc:
                    log.warning("MCP server %s of team %s kept in the team's settings: %s", name, team.id, exc)
                    continue
                team = await self.remove(team, name)
                moved.append(cid)
        if moved:
            log.info("moved MCP server(s) %s to Connections", ", ".join(moved))
        return moved

    def _runtime_entry(self, team: Team, name: str, server: McpServer) -> dict[str, Any]:
        """The shape both runtimes accept today (runtimes/kiro_acp.py acp_mcp_entry, the Claude SDK's `mcp_servers`).
        Neither takes a per-server timeout, so `timeout_s` is not passed on (it bounds the "Thử" check)."""
        stored = self._secrets(team.id, name)
        if server.legacy_inline_secret:
            for part in (server.env, server.headers):
                for key, value in part.items():
                    if secret_looking(key, value):
                        self._register(value)
        if server.type == "stdio":
            env = {**server.env, **{n: stored[n] for n in server.secret_env}}
            return {"type": "stdio", "command": server.command, "args": list(server.args), "env": env}
        headers = {**server.headers, **{n: stored[n] for n in server.secret_headers}}
        return {"type": server.type, "url": server.url, "headers": headers}

    # ---- writing ---------------------------------------------------------------------------------------------

    async def save(self, team: Team, name: str, server: McpServer | dict[str, Any], secrets: dict[str, str | None] | None = None) -> Team:
        """Create or change a server. `secrets`: name → value for the names under `secret_env` / `secret_headers`;
        a missing, None or empty value keeps what is stored. Anything invalid is refused and nothing changes."""
        try:
            check_mcp_name(name)
            raw = server.model_dump() if isinstance(server, McpServer) else dict(server)
            # the flags of an old stored entry are never taken from a person: a saved server is always in the strict shape
            server = McpServer.model_validate({**raw, "legacy_inline_secret": False, "invalid": ""})
        except ValidationError as exc:
            raise McpServerError(validation_text(exc)) from None
        except ValueError as exc:
            raise McpServerError(str(exc)) from None
        names = server.secret_env if server.type == "stdio" else server.secret_headers
        given = {str(k): str(v) for k, v in (secrets or {}).items() if v}
        unknown = sorted(set(given) - set(names))
        if unknown:
            field_name = "secret_env" if server.type == "stdio" else "secret_headers"
            raise McpServerError(f"secrets: «{', '.join(unknown)}» chưa được khai tên ở {field_name}")
        stored = self._secrets(team.id, name)
        kept = {n: given.get(n) or stored.get(n, "") for n in names}
        kept = {n: v for n, v in kept.items() if v}
        path = self.secret_path(team.id, name)
        if kept:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(kept), encoding="utf-8")
            for value in kept.values():
                self._register(value)
        else:
            path.unlink(missing_ok=True)
        settings = team.settings.model_copy(update={"mcp_servers": {**team.settings.mcp_servers, name: server}})
        return await self.office.teams.update_team(team.model_copy(update={"settings": settings}))

    async def remove(self, team: Team, name: str) -> Team:
        if name not in team.settings.mcp_servers:
            raise NotFound(f"Team {team.name} không có MCP server '{name}'")
        servers = {k: v for k, v in team.settings.mcp_servers.items() if k != name}
        if MCP_NAME_RE.match(name):
            self.secret_path(team.id, name).unlink(missing_ok=True)
        settings = team.settings.model_copy(update={"mcp_servers": servers})
        return await self.office.teams.update_team(team.model_copy(update={"settings": settings}))

    # ---- trying a server -------------------------------------------------------------------------------------

    async def test(self, team: Team, name: str) -> dict[str, Any]:
        """Start / connect the server once and list its tools, split into those that would run unattended and those
        that would ask. A server that is switched off can be tried too. Never raises for a server that does not
        answer: the reason comes back as plain text."""
        server = team.settings.mcp_servers.get(name)
        if server is None:
            raise NotFound(f"Team {team.name} không có MCP server '{name}'")
        if server.invalid:
            return {"ok": False, "error": f"Cấu hình cũ không dùng được: {server.invalid}"}
        missing = self._missing(team, name, server)
        if missing:
            return {"ok": False, "error": f"Thiếu bí mật {', '.join(missing)}: nhập rồi lưu trước khi thử"}
        entry = self._runtime_entry(team, name, server)
        timeout = float(server.timeout_s or TEST_TIMEOUT_S)
        try:
            tools = await list_tools(entry, timeout)
        except Exception as exc:  # ConnectorError carries a plain Vietnamese line; anything else is named by its type
            from mimions.ports.connection import ConnectorError

            said = str(exc) if isinstance(exc, ConnectorError) else f"MCP: không thử được server ({type(exc).__name__})"
            return {"ok": False, "error": self.office.redact(said)}
        names = sorted(dict.fromkeys(tools))
        unattended = [t for t in names if mcp_unattended(server.allowed_tools, t)]
        return {"ok": True, "tools": names, "unattended": unattended, "asks": [t for t in names if t not in unattended]}


async def list_tools(entry: dict[str, Any], timeout_s: float) -> list[str]:
    """The tool names of one server (a resolved runtime entry), through the MCP client of adapters/generic/mcp.py:
    started, asked once, stopped. Raises ConnectorError with a plain reason."""
    from mimions.adapters.generic import mcp as client
    from mimions.ports.connection import ConnectorError

    kind = entry["type"]
    if kind == "stdio":
        config = client.McpServerConfig(type="stdio", command=entry["command"], args=entry["args"])
        opener = functools.partial(client._stdio, config, dict(entry["env"]))
        what = f"MCP server «{Path(entry['command']).name}»"
    else:
        config = client.McpServerConfig(type=kind, url=entry["url"])
        opener = functools.partial(client._http, config, dict(entry["headers"]))
        what = "MCP server"
    link = client._Link(opener, timeout_s, what)
    try:
        session = await link.get()
        names: list[str] = []
        cursor = None
        try:
            async with asyncio.timeout(timeout_s):
                for _ in range(MAX_TOOL_PAGES):
                    listed = await (session.list_tools(cursor) if cursor else session.list_tools())
                    names += [str(getattr(tool, "name", "")) for tool in getattr(listed, "tools", None) or []]
                    cursor = getattr(listed, "next_cursor", None) or getattr(listed, "nextCursor", None)
                    if not cursor:
                        break
        except TimeoutError:
            raise ConnectorError("network", f"MCP: server không trả lời danh sách tool trong {timeout_s:g} giây") from None
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorError("network", f"MCP: server không đưa được danh sách tool ({type(exc).__name__})") from None
        return [n for n in names if n]
    finally:
        await link.close()


def prepare_connection(connection_id: str, config: dict[str, Any], secret: dict[str, str] | None) -> tuple[dict[str, Any], dict[str, str] | None]:
    """A server as people paste it (env / headers holding tokens, as other clients take it), made safe to store: every
    value that looks like a secret moves to the secret store and the config keeps only its name. A value shown as
    `•••` is a secret already stored and stays as it is. A token typed in the form goes with an http server as
    `Authorization: Bearer`."""
    from mimions.ports.connection import ConnectorError

    if connection_id in MCP_RESERVED_NAMES:
        raise ConnectorError("invalid", f"id «{connection_id}» là tên dành riêng cho tool của office, hãy chọn tên khác")
    config = dict(config)
    server = dict(config.get("server") or {})
    moved: dict[str, str] = {}
    if str(server.get("type") or "stdio") == "stdio":
        env, secret_env = dict(server.get("env") or {}), dict(config.get("secret_env") or {}) if isinstance(config.get("secret_env"), dict) else {}
        for name, value in list(env.items()):
            value = "" if value is None else str(value)
            if value == KEEP or secret_looking(name, value):
                env.pop(name)
                secret_env[name] = secret_env.get(name, name)
                if value != KEEP:
                    moved[secret_env[name]] = value
        server["env"] = env
        if secret_env:
            config["secret_env"] = secret_env
    else:
        headers = dict(server.get("headers") or {})
        for name, value in list(headers.items()):
            value = "" if value is None else str(value)
            if value != KEEP and not secret_looking(name, value):
                continue
            headers.pop(name)
            bearer = name.lower() == "authorization" and (value == KEEP or value.lower().startswith("bearer "))
            config["auth"], config["auth_header"] = ("bearer", "") if bearer else ("header", name)
            if value != KEEP:
                moved["token"] = value[7:].strip() if bearer else value
        server["headers"] = headers
        if (secret or {}).get("token") and config.get("auth", "none") == "none":
            config["auth"] = "bearer"
    config["server"] = server
    if moved:
        secret = {**(secret or {}), **moved}
    _check_like_any_server(config)
    return config, secret


def _check_like_any_server(config: dict[str, Any]) -> None:
    """The same rules as every MCP server the AI is given (domain/team.py McpServer): no shell, no secret in the config."""
    from mimions.ports.connection import ConnectorError

    server = config.get("server") or {}
    stdio = str(server.get("type") or "stdio") == "stdio"
    auth = config.get("auth", "none")
    try:
        McpServer.model_validate({
            "type": server.get("type") or "stdio", "command": server.get("command", "") if stdio else "", "args": server.get("args") or [] if stdio else [],
            "env": server.get("env") or {} if stdio else {}, "secret_env": list(config.get("secret_env") or []) if stdio else [],
            "url": "" if stdio else server.get("url", ""), "headers": {} if stdio else server.get("headers") or {},
            "secret_headers": [config.get("auth_header") or "Authorization"] if not stdio and auth != "none" else [],
            "allowed_tools": config.get("allowed_tools") or [],
        })  # fmt: skip
    except ValidationError as exc:
        raise ConnectorError("invalid", validation_text(exc)) from None
