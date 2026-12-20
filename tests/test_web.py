from __future__ import annotations

import contextlib

import pytest
from fastapi.testclient import TestClient

from minions.app import Office
from minions.config import Settings
from minions.web.server import create_app

from .fakes import FakeRuntime
from .seed import seed_db

TOKEN = "t" * 40
HEADERS = {"X-Requested-With": "minions"}


@pytest.fixture
def client(tmp_path):
    office = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()  # aiosqlite must be opened on the client's event loop
        yield
        await office.db.close()

    app.router.lifespan_context = lifespan

    with TestClient(app, base_url="http://localhost:8765") as c:
        yield c


def login(client: TestClient) -> None:
    r = client.get(f"/login?t={TOKEN}", follow_redirects=False)
    assert r.status_code == 303


def test_api_requires_login(client):
    assert client.get("/api/board").status_code == 401
    assert client.get("/login?t=wrong").status_code == 401
    assert client.get("/team").status_code == 401


def test_foreign_host_is_rejected(client):
    login(client)
    assert client.get("/api/board", headers={"host": "evil.example"}).status_code == 403


def test_mutations_need_custom_header(client):
    login(client)
    assert client.post("/api/tasks", json={"title": "x"}).status_code == 403


def test_security_headers_and_pages(client):
    login(client)
    assert client.get("/", follow_redirects=False).headers["location"] == "/team"
    r = client.get("/team")
    assert r.status_code == 200
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert client.get("/static/team/team.js").headers["content-type"].startswith("text/javascript")


def test_unknown_ticket_and_conversation(client):
    login(client)
    assert client.get("/api/tickets/AO-999").status_code == 404
    assert client.post("/api/conversations/nope/messages", json={"body": "x"}, headers=HEADERS).status_code == 404
    assert client.post("/api/interactions/nope/answer", json={"approved": True}, headers=HEADERS).status_code == 404
