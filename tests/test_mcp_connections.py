"""MCP servers as connections (Cài đặt › Kết nối): pasted as other MCP clients take them, secrets moved to the secret
store, attached to the AI's runs with the tools that run unattended, and the servers kept in a team's settings moved
there once at start."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import pytest

from minions.app import Office
from minions.config import Settings
from minions.ports.connection import ConnectionSpec, ConnectorError

from .fakes import FakeRuntime
from .seed import seed_db

TOKEN = "ghp_0123456789abcdefABCDEF0123456789abcd"


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


def stored_secret(office: Office, cid: str) -> dict[str, str]:
    return json.loads(office.connections.secret_path(cid).read_text(encoding="utf-8"))


async def test_a_pasted_stdio_server_keeps_its_token_in_the_secret_store(office: Office) -> None:
    server = {"type": "stdio", "command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
              "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": TOKEN, "GITHUB_HOST": "github.com"}}  # fmt: skip
    spec = await office.connections.save(ConnectionSpec(id="github-mcp", use="mcp", config={"server": server}, description="Repo GitHub"))
    assert spec.config["server"]["env"] == {"GITHUB_HOST": "github.com"}, "the token never stays in the config"
    assert spec.config["secret_env"] == {"GITHUB_PERSONAL_ACCESS_TOKEN": "GITHUB_PERSONAL_ACCESS_TOKEN"}
    assert stored_secret(office, "github-mcp") == {"GITHUB_PERSONAL_ACCESS_TOKEN": TOKEN}

    # edited again with the token shown masked: the stored value is kept
    masked = {**server, "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "•••", "GITHUB_HOST": "ghe.acme"}}
    await office.connections.save(spec.model_copy(update={"config": {"server": masked, "allowed_tools": ["get_*"]}}))
    again = await office.connections.get("github-mcp")
    assert again.config["server"]["env"] == {"GITHUB_HOST": "ghe.acme"} and again.config["allowed_tools"] == ["get_*"]
    assert stored_secret(office, "github-mcp") == {"GITHUB_PERSONAL_ACCESS_TOKEN": TOKEN}


async def test_a_pasted_http_server_sends_its_token_as_bearer(office: Office) -> None:
    server = {"type": "http", "url": "https://mcp.acme.example/mcp", "headers": {"Authorization": f"Bearer {TOKEN}", "X-Site": "acme"}}
    spec = await office.connections.save(ConnectionSpec(id="acme", use="mcp", config={"server": server}))
    assert spec.config["auth"] == "bearer" and spec.config["server"]["headers"] == {"X-Site": "acme"}
    assert stored_secret(office, "acme") == {"token": TOKEN}
    # a token typed in the form's token box, with a bare URL
    bare = await office.connections.save(ConnectionSpec(id="bare", use="mcp", config={"server": {"type": "http", "url": "https://mcp.acme.example/b"}}), secret={"token": TOKEN})
    assert bare.config["auth"] == "bearer"


async def test_the_rules_of_any_mcp_server_apply(office: Office) -> None:
    with pytest.raises(ConnectorError, match="không chạy qua shell"):
        await office.connections.save(ConnectionSpec(id="sh", use="mcp", config={"server": {"type": "stdio", "command": "bash", "args": ["-c", "x"]}}))
    with pytest.raises(ConnectorError, match="dành riêng"):
        await office.connections.save(ConnectionSpec(id="office", use="mcp", config={"server": {"type": "stdio", "command": "npx"}}))


async def test_mcp_connections_are_attached_to_the_ai(office: Office) -> None:
    server = {"type": "stdio", "command": "npx", "args": ["-y", "@acme/docs-mcp"], "env": {"DOCS_TOKEN": TOKEN}}
    await office.connections.save(ConnectionSpec(id="docs", use="mcp", config={"server": server, "allowed_tools": ["search_*"]}, description="Tài liệu nội bộ"))
    await office.connections.save(ConnectionSpec(id="off", use="mcp", config={"server": server}, enabled=False))
    attached = await office.mcp_servers.for_run(None, office.sourcehub.scope(None))
    assert attached.servers == {"docs": {"type": "stdio", "command": "npx", "args": ["-y", "@acme/docs-mcp"], "env": {"DOCS_TOKEN": TOKEN}}}
    assert attached.allowed == {"docs": ["search_*"]}
    assert TOKEN not in office.redact(f"lộ {TOKEN}"), "the secret of a server is masked wherever the office writes"
    lines = await office.connections.source_lines(office.sourcehub.scope(None))
    assert "- docs (MCP server, tool mcp__docs__…): Tài liệu nội bộ" in lines


async def test_servers_of_a_team_move_to_connections_once(office: Office) -> None:
    team_id = await office.teams.default_team_id(create=True)
    team = await office.teams.get_team(team_id)
    stdio = {"type": "stdio", "command": "npx", "args": ["-y", "@acme/bb-mcp"], "env": {"BB_URL": "https://git.acme"}, "secret_env": ["BB_TOKEN"],
             "allowed_tools": ["get_*"], "disabled": True}  # fmt: skip
    team = await office.mcp_servers.save(team, "bitbucket", stdio, {"BB_TOKEN": TOKEN})
    http = {"type": "http", "url": "https://mcp.acme.example/jira", "secret_headers": ["Authorization"]}
    team = await office.mcp_servers.save(team, "jira", http, {"Authorization": f"Bearer {TOKEN}"})

    assert sorted(await office.mcp_servers.move_to_connections()) == ["bitbucket", "jira"]
    assert (await office.teams.get_team(team_id)).settings.mcp_servers == {}
    assert not office.mcp_servers.secret_path(team_id, "bitbucket").exists()
    bb = await office.connections.get("bitbucket")
    assert (bb.use, bb.enabled, bb.config["allowed_tools"], bb.config["secret_env"]) == ("mcp", False, ["get_*"], {"BB_TOKEN": "BB_TOKEN"})
    assert stored_secret(office, "bitbucket") == {"BB_TOKEN": TOKEN}
    jira = await office.connections.get("jira")
    assert jira.config["auth"] == "bearer" and stored_secret(office, "jira") == {"token": TOKEN}
    assert await office.mcp_servers.move_to_connections() == [], "nothing left to move"
