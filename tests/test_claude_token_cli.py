"""The real Claude CLI, run by the office with its own token, never sees the machine owner's ~/.claude (AO-98).

A fake Anthropic API on localhost records every request body and answers with the plan's rate-limit headers; a fake
home folder holds a ~/.claude.json with a bait account email. The token is a fake: the fake API takes any. The control
case runs without a token and must see the email: it proves the set-up would catch it.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mimions.runtimes.base import TurnResult, TurnSpec
from mimions.runtimes.claude_sdk import ClaudeSdkRuntime
from mimions.runtimes.session_store import DbSessionStore
from mimions.security.redact import Redactor
from mimions.services.claude_login import ClaudeLogin
from mimions.store import Database

from .seed import seed_db
from .test_claude_private_sources_cli import BUNDLED_CLI, MODEL, _AllowGate

ENV_PROMPT = "KIEM_ENV"  # the fake API answers this prompt with a Bash call that prints the environment
ENV_COMMAND = 'env; printenv CLAUDE_CODE_OAUTH_TOKEN; echo "VAL=$CLAUDE_CODE_OAUTH_TOKEN"'
RESET_AT = 1_893_456_000  # 2030-01-01 00:00 UTC, in the reset header
OWNER_TOKEN = f"oauth-gia-chu-may-{secrets.token_hex(8)}"

pytestmark = pytest.mark.skipif(not BUNDLED_CLI.exists(), reason="the Claude CLI bundled with claude-agent-sdk is not installed")


def _stream(block: dict[str, Any], delta: dict[str, Any], stop: str) -> bytes:
    start = {"id": "msg_fake", "type": "message", "role": "assistant", "model": MODEL, "content": [], "stop_reason": None,
             "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}
    events = [
        ("message_start", {"type": "message_start", "message": start}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": block}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


def _reply(body: str) -> bytes:
    compact = body.replace(" ", "")
    if ENV_PROMPT in body and '"name":"Bash"' in compact and "tool_result" not in compact:
        command = json.dumps({"command": ENV_COMMAND, "description": "show env"})
        return _stream({"type": "tool_use", "id": "toolu_fake1", "name": "Bash", "input": {}}, {"type": "input_json_delta", "partial_json": command}, "tool_use")
    return _stream({"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}, "end_turn")


class _FakeAnthropic(BaseHTTPRequestHandler):
    """Streams every model call with the plan's rate-limit headers and keeps the request bodies on the server."""

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", errors="replace")
        self.server.bodies.append(body)  # type: ignore[attr-defined]  # set by the home fixture
        payload = _reply(body) if '"stream":true' in body.replace(" ", "") else b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("anthropic-ratelimit-unified-status", self.server.limit_status)  # type: ignore[attr-defined]
        self.send_header("anthropic-ratelimit-unified-reset", str(RESET_AT))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  # keep the test output quiet
        return


@dataclass
class _Office:
    """The office's Claude runtime on a stand-in machine: a fake owner's home, a data folder and the fake API."""

    project: Path
    home: Path
    data_dir: Path
    base_url: str
    bodies: list[str]
    server: ThreadingHTTPServer
    store: DbSessionStore
    email: str = field(default_factory=lambda: f"chu-may-{secrets.token_hex(6)}@example.com")
    token: str = field(default_factory=lambda: f"oauth-gia-{secrets.token_hex(16)}")

    def __post_init__(self) -> None:
        self.login = ClaudeLogin(self.data_dir, Redactor())
        account = {"oauthAccount": {"emailAddress": self.email, "accountUuid": "0f6c3a52-1d7e-4b8a-9c2f-5e4d3b2a1908"}}
        (self.home / ".claude.json").write_text(json.dumps(account), encoding="utf-8")

    def env(self) -> dict[str, str]:
        # without the office's token the CLI runs on the owner's own OAuth sign-in (an env token stands in for /login):
        # the CLI only adds the account email of ~/.claude.json on an OAuth sign-in, never with an API key
        return {"ANTHROPIC_BASE_URL": self.base_url, **({} if self.login.token() else {"CLAUDE_CODE_OAUTH_TOKEN": OWNER_TOKEN})}

    async def turn(self, prompt: str = "Chào", *, resume: str | None = None, env: dict[str, str] | None = None) -> TurnResult:
        events: list[tuple[str, dict[str, Any]]] = []

        async def sink(kind: str, data: dict[str, Any]) -> None:
            events.append((kind, data))

        spec = TurnSpec(
            run_id="run_ao98", prompt=prompt, cwd=self.project, system_prompt="Bạn là Mimions", model=MODEL, tools=["Bash"],
            coding_preset=True, resume_session_id=resume, env={**self.env(), **(env or {})},
        )
        runtime = ClaudeSdkRuntime(session_store=self.store, login_env=self.login.env)
        result = await runtime.run_turn(spec, _AllowGate(), sink)
        self.events = events
        return result

    def sent(self, text: str) -> bool:
        return any(text in body for body in self.bodies)

    def tool_results(self) -> list[str]:
        return [body for body in self.bodies if "tool_result" in body]


@pytest.fixture
async def office(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Office]:
    for name in list(os.environ):  # the office machine's own Claude login and settings stay out of the test
        if name.startswith(("CLAUDE", "ANTHROPIC")):
            monkeypatch.delenv(name)
    home = tmp_path / "chu-may"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    project = (tmp_path / "du-an").resolve()
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    db_path = tmp_path / "office.db"
    seed_db(db_path)
    db = Database(db_path)
    await db.open()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAnthropic)
    server.bodies = []  # type: ignore[attr-defined]
    server.limit_status = "allowed"  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield _Office(project, home, tmp_path / "data", f"http://127.0.0.1:{server.server_address[1]}", server.bodies, server, DbSessionStore(db))  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()
        await db.close()


def _snapshot(folder: Path) -> dict[str, tuple[int, bytes]]:
    return {str(path): (path.stat().st_mtime_ns, path.read_bytes()) for path in folder.rglob("*") if path.is_file()}


async def test_ac4_co_token_request_khong_chua_email_chu_may(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn()

    assert office.bodies, "the CLI never reached the fake API"
    assert not office.sent(office.email)


async def test_ac4_spec_tro_config_ve_home_chu_may_van_khong_co_email(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn(env={"CLAUDE_CONFIG_DIR": str(office.home)})  # the folder that holds the bait .claude.json

    assert office.bodies, "the CLI never reached the fake API"
    assert not office.sent(office.email)


async def test_ac5_khong_token_request_chua_email_chu_may(office: _Office) -> None:
    await office.turn()

    assert office.sent(office.email)


async def test_ac6_co_token_khong_doi_file_trong_home_chu_may(office: _Office) -> None:
    (office.home / ".claude" / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
    office.login.save(office.token)
    before = _snapshot(office.home)

    await office.turn()

    assert _snapshot(office.home) == before


async def test_ac6_claude_rong_cua_chu_may_van_rong_sau_luot_co_token(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn()

    assert list((office.home / ".claude").iterdir()) == []


async def test_ac7_co_token_nhan_su_kien_rate_limit_theo_header(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn()

    limits = [data for kind, data in office.events if kind == "rate_limit"]
    assert limits[-1]["status"] == "allowed"
    assert limits[-1]["resets_at"] == RESET_AT


async def test_ac7_header_rejected_cho_su_kien_rate_limit_rejected(office: _Office) -> None:
    office.login.save(office.token)
    office.server.limit_status = "rejected"  # type: ignore[attr-defined]

    await office.turn()

    limits = [data for kind, data in office.events if kind == "rate_limit"]
    assert limits[-1]["status"] == "rejected"


async def test_ac8_phien_tao_khi_chua_co_token_resume_sau_khi_luu_token_giu_session_id(office: _Office) -> None:
    first = await office.turn()
    office.login.save(office.token)

    resumed = await office.turn("Tiếp tục", resume=first.session_id)

    assert resumed.session_id == first.session_id


async def test_ac8_phien_tao_khi_co_token_resume_sau_khi_xoa_token_giu_session_id(office: _Office) -> None:
    office.login.save(office.token)
    first = await office.turn()
    office.login.clear()

    resumed = await office.turn("Tiếp tục", resume=first.session_id)

    assert resumed.session_id == first.session_id


async def test_ac17_bash_env_cua_ai_khong_thay_token(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn(ENV_PROMPT)

    assert office.tool_results(), "the AI's Bash call never ran"
    assert not any(office.token in body for body in office.tool_results())


async def test_ac17_lenh_bash_da_chay_that_va_in_ra_env(office: _Office) -> None:
    office.login.save(office.token)

    await office.turn(ENV_PROMPT)

    assert any("PATH=" in body for body in office.tool_results())
    assert any("VAL=" in body for body in office.tool_results())
