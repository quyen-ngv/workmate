"""AO-86: closing the office has a limit (a hard exit with the code asked for), and `mimions supervise` kills an office
that asked to exit and is still alive RESTART_WAIT_S later (20/12 10:09: dead for 10 minutes)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.services.selfimprove import EXIT_REQUESTED, RESTART_EXIT
from mimions.supervise import Supervisor

from .fakes import FakeRuntime
from .seed import seed_db


async def opened_office(tmp_path: Path) -> Office:
    office = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False), runtime=FakeRuntime(scripts=[]))
    seed_db(office.settings.db_path)
    await office.open()
    return office


async def until(check: object, timeout: float = 5) -> None:
    end = time.monotonic() + timeout
    while not check():  # type: ignore[operator]
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


async def close_hanging(office: Office, monkeypatch: pytest.MonkeyPatch, part: object, method: str) -> list[int]:
    """Close the office with `part.method` never finishing; returns the codes os._exit was called with."""
    exits: list[int] = []
    monkeypatch.setattr(os, "_exit", exits.append)
    monkeypatch.setattr(part, method, asyncio.Event().wait)
    office.request_exit(RESTART_EXIT)
    closing = asyncio.create_task(office.close(hard_exit_s=0.1))
    await until(lambda: exits)
    closing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await closing
    return exits


async def test_ac7_a_close_that_hangs_exits_hard_with_the_code_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    office = await opened_office(tmp_path)

    exits = await close_hanging(office, monkeypatch, office.ui, "close")

    assert exits == [RESTART_EXIT]


async def test_ac7_a_scheduler_that_never_stops_still_ends_in_a_hard_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    office = await opened_office(tmp_path)

    exits = await close_hanging(office, monkeypatch, office.scheduler, "shutdown")

    assert exits == [RESTART_EXIT]


async def test_ac7_the_hard_exit_waits_while_a_merge_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    office = await opened_office(tmp_path)
    exits: list[int] = []
    polls: list[bool] = []
    merging = threading.Event()
    merging.set()
    monkeypatch.setattr(os, "_exit", exits.append)
    monkeypatch.setattr(office.ui, "close", asyncio.Event().wait)
    monkeypatch.setattr(office.merges, "merging", lambda: polls.append(True) or merging.is_set())
    closing = asyncio.create_task(office.close(hard_exit_s=0.05))

    await until(lambda: len(polls) >= 2)
    exited_while_merging = list(exits)

    merging.clear()
    await until(lambda: exits)  # the timer's thread must end on the fake os._exit, never on the real one
    closing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await closing
    assert exited_while_merging == []


async def test_ac7_the_hard_exit_closes_office_db_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    office = await opened_office(tmp_path)

    await close_hanging(office, monkeypatch, office.ui, "close")

    with pytest.raises(RuntimeError, match="Database is not open"):
        _ = office.db.conn


async def test_ac8_asking_to_exit_leaves_the_signal_for_the_supervisor(tmp_path: Path) -> None:
    office = await opened_office(tmp_path)

    office.request_exit(RESTART_EXIT)
    await office.close()

    assert json.loads((tmp_path / "home" / EXIT_REQUESTED).read_text(encoding="utf-8"))["code"] == RESTART_EXIT


# ---- the supervisor --------------------------------------------------------------------------------------------------

FAKE_OFFICE = r"""
import http.server, json, os, sys, threading, time
home, state, mode = os.environ["FAKE_HOME"], os.environ["FAKE_STATE"], os.environ["FAKE_MODE"]
n = int(open(state).read()) if os.path.exists(state) else 0
open(state, "w").write(str(n + 1))
port = int(sys.argv[sys.argv.index("--port") + 1])
def answered():
    if n == 0 and mode != "stale":
        open(os.path.join(home, "exit-requested.json"), "w").write(json.dumps({"code": 75}))
        if mode == "exits":
            os._exit(75)
        return  # asked to exit and never does (a thread that cannot be cancelled keeps it alive)
    if mode == "stale":
        time.sleep(3)  # alive past the wait: a signal left from before must not kill it
    server.shutdown()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"{}")
        threading.Thread(target=answered).start()
    def log_message(self, *a):
        pass
server = http.server.HTTPServer(("127.0.0.1", port), H)
server.serve_forever()
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def supervisor(tmp_path: Path, mode: str) -> Supervisor:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    script = tmp_path / "fake_office.py"
    script.write_text(FAKE_OFFICE, encoding="utf-8")
    port = free_port()
    sup = Supervisor(argparse.Namespace(home=str(home), host=None, port=port, no_browser=True), health_timeout_s=15, crash_delays_s=(0.1,), restart_wait_s=1)
    sup.base = [sys.executable, str(script), "--port", str(port)]
    sup.env.update(FAKE_HOME=str(home), FAKE_STATE=str(tmp_path / "state"), FAKE_MODE=mode)
    return sup


def run_within(sup: Supervisor, timeout: float = 40) -> int | None:
    """sup.run() in a thread: its exit code, or None when it still runs after `timeout` (its office is then killed)."""
    result: list[int] = []
    thread = threading.Thread(target=lambda: result.append(sup.run()), daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive() and sup.current is not None:
        sup.current.stop()
    return result[0] if result else None


def starts(tmp_path: Path) -> int:
    return int((tmp_path / "state").read_text())


def test_ac8_an_office_that_asked_to_exit_and_hangs_is_killed_and_started_again(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sup = supervisor(tmp_path, "hangs")

    code = run_within(sup)

    assert (code, starts(tmp_path)) == (0, 2)
    assert "office xin thoát (mã 75) nhưng sau 1s vẫn chạy: dừng cả cây tiến trình" in capsys.readouterr().out


def test_ac8_an_office_that_exits_within_the_wait_is_not_killed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sup = supervisor(tmp_path, "exits")

    code = run_within(sup)

    assert (code, starts(tmp_path)) == (0, 2)
    assert "dừng cả cây tiến trình" not in capsys.readouterr().out


def test_ac8_a_signal_left_from_an_earlier_process_does_not_kill_the_new_one(tmp_path: Path) -> None:
    sup = supervisor(tmp_path, "stale")
    signal = tmp_path / "home" / EXIT_REQUESTED
    signal.write_text(json.dumps({"code": RESTART_EXIT}), encoding="utf-8")
    os.utime(signal, (time.time() - 3600, time.time() - 3600))

    code = run_within(sup)

    assert (code, starts(tmp_path)) == (0, 1)
