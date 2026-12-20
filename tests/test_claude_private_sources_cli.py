"""The real Claude CLI, run by the office, sends no auto-memory or CLAUDE.md of the machine's owner to the model (AO-95).

A fake Anthropic API on localhost records every request body; a temporary CLAUDE_CONFIG_DIR stands in for the owner's
~/.claude, so the owner's account and files are never touched. The control cases run the CLI without the office flags
and must see the bait: they prove the fake set-up would catch a leak.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest

from minions.runtimes.base import GateDecision, GateResult, TurnSpec
from minions.runtimes.claude_sdk import ClaudeSdkRuntime

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
MODEL = "claude-sonnet-4-5"
CLI_TIMEOUT_S = 120

pytestmark = pytest.mark.skipif(not BUNDLED_CLI.exists(), reason="the Claude CLI bundled with claude-agent-sdk is not installed")


def _message(text: str) -> dict[str, Any]:
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1},
    }


def _stream(text: str) -> bytes:
    start = {**_message(""), "content": [], "stop_reason": None}
    events = [
        ("message_start", {"type": "message_start", "message": start}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


class _FakeAnthropic(BaseHTTPRequestHandler):
    """Answers every model call with "ok" and keeps the request bodies on the server."""

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", errors="replace")
        self.server.bodies.append(body)  # type: ignore[attr-defined]  # set by _fake_api
        streamed = '"stream":true' in body.replace(" ", "")
        payload = _stream("ok") if streamed else json.dumps(_message("ok")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if streamed else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        payload = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  # keep the test output quiet
        return


@dataclass
class _Home:
    """A stand-in for the owner's machine: a project folder, its ~/.claude and the fake API it talks to."""

    project: Path
    config_dir: Path
    base_url: str
    bodies: list[str]

    def env(self) -> dict[str, str]:
        return {"CLAUDE_CONFIG_DIR": str(self.config_dir), "ANTHROPIC_BASE_URL": self.base_url, "ANTHROPIC_API_KEY": "sk-ant-test-fake"}

    def add_auto_memory(self, text: str) -> None:
        folder = self.config_dir / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(self.project)) / "memory"
        folder.mkdir(parents=True)
        (folder / "MEMORY.md").write_text(f"- [Ghi chú riêng](note.md) — {text}\n", encoding="utf-8")

    def add_user_claude_md(self, text: str) -> None:
        (self.config_dir / "CLAUDE.md").write_text(f"# Quy ước riêng của chủ máy\n\n{text}\n", encoding="utf-8")

    def sent(self, text: str) -> bool:
        return any(text in body for body in self.bodies)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Home]:
    for name in list(os.environ):  # the office machine's own Claude login and settings stay out of the test
        if name.startswith(("CLAUDE", "ANTHROPIC")):
            monkeypatch.delenv(name)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAnthropic)
    server.bodies = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    project = (tmp_path / "du-an").resolve()
    project.mkdir()
    # The CLI keeps auto-memory per git root: its own repo keeps the folder off the repo that holds tmp_path.
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    config_dir = tmp_path / "claude-home"
    config_dir.mkdir()
    try:
        yield _Home(project, config_dir, f"http://127.0.0.1:{server.server_address[1]}", server.bodies)  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()


class _AllowGate:
    async def before_tool(self, tool: str, args: dict[str, Any], tool_use_id: str | None) -> GateResult:
        return GateResult(GateDecision.ALLOW)

    async def after_tool(self, tool: str, args: dict[str, Any], result: Any) -> None:
        return None


async def _ignore(kind: str, data: dict[str, Any]) -> None:
    return None


async def _office_turn(home: _Home) -> None:
    spec = TurnSpec(
        run_id="run_ao95", prompt="Chào", cwd=home.project, system_prompt="Bạn là Minions", model=MODEL, tools=["Read"],
        coding_preset=True, env=home.env(),
    )
    await ClaudeSdkRuntime().run_turn(spec, _AllowGate(), _ignore)


def _bare_cli_turn(home: _Home) -> None:
    """One turn of the CLI started by hand, without the office's flags."""
    subprocess.run(
        [str(BUNDLED_CLI), "-p", "Chào", "--model", MODEL],
        cwd=home.project, env={**os.environ, **home.env()}, capture_output=True, timeout=CLI_TIMEOUT_S, check=False,
    )


def _bait() -> str:
    return f"moi-{secrets.token_hex(8)}"


async def test_ac4_office_turn_sends_no_auto_memory(home: _Home) -> None:
    bait = _bait()
    home.add_auto_memory(bait)

    await _office_turn(home)

    assert home.bodies, "the CLI never reached the fake API"  # TC-9
    assert not home.sent(bait)


def test_ac5_bare_cli_turn_sends_the_auto_memory(home: _Home) -> None:
    bait = _bait()
    home.add_auto_memory(bait)

    _bare_cli_turn(home)

    assert home.sent(bait)  # TC-10


async def test_ac3_machine_env_turning_auto_memory_on_still_sends_none(home: _Home, monkeypatch: pytest.MonkeyPatch) -> None:
    bait = _bait()
    home.add_auto_memory(bait)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")

    await _office_turn(home)

    assert home.bodies, "the CLI never reached the fake API"  # TC-8
    assert not home.sent(bait)


async def test_ac6_office_turn_sends_no_user_claude_md(home: _Home) -> None:
    bait = _bait()
    home.add_user_claude_md(bait)

    await _office_turn(home)

    assert home.bodies, "the CLI never reached the fake API"  # TC-11
    assert not home.sent(bait)


def test_ac6_bare_cli_turn_sends_the_user_claude_md(home: _Home) -> None:
    bait = _bait()
    home.add_user_claude_md(bait)

    _bare_cli_turn(home)

    assert home.sent(bait)  # TC-12
