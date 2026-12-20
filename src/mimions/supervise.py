"""`mimions supervise`: run `mimions serve` and keep it running with nobody at the keyboard.

- The office exits with RESTART_EXIT after merging a change to its own code (services/selfimprove.py), with a marker
  in the data folder naming main before and after the merge. The supervisor syncs the dependencies when
  pyproject.toml / uv.lock changed (`uv sync`, the only use of uv), starts the new code and waits for /healthz.
  When it does not come up, main goes back to the commit before the merge (`git reset --keep`: changes in the folder
  are kept, nothing is forced), the old code starts again, and the reason is left for the office to put on the
  ticket.
- Any other exit but 0 (a crash) starts the office again after a pause that grows while it keeps crashing. Exit 0
  (stopped on purpose) and Ctrl+C end the supervisor too.

The office's output goes to the console and to <data>/logs/serve.log.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import IO, Any

from mimions.config import load_settings
from mimions.proctree import kill_tree
from mimions.services.selfimprove import EXIT_REQUESTED, MARKER, RESTART_EXIT, RESULT, SUPERVISED_ENV

HEALTH_TIMEOUT_S = 120  # a new version must answer /healthz within this long
RESTART_WAIT_S = 60  # the office asked to exit and is still alive this long after: its tree is killed (Owner, AO-86 Q4)
POLL_S = 1.0
CRASH_DELAYS_S = (2, 5, 15, 30, 60, 120, 300)  # the pause before each start after a crash, growing while it repeats
STABLE_S = 600  # running this long resets the crash pause
DEPENDENCY_FILES = ("pyproject.toml", "uv.lock")


def say(text: str) -> None:
    print(f"[supervise] {text}", flush=True)


def find_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    for name in ("uv.exe", "uv"):
        candidate = Path.home() / ".local" / "bin" / name
        if candidate.exists():
            return str(candidate)
    return None


def git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def deps_changed(repo: Path, before: str, after: str) -> bool:
    code, out = git(repo, "diff", "--name-only", before, after, "--", *DEPENDENCY_FILES)
    return code != 0 or bool(out.strip())


def uv_sync(repo: Path) -> tuple[bool, str]:
    """Bring the environment to the lock file. The project itself is installed in editable mode already (its code is
    read from src/), and its entry script is in use by this process: it is left alone."""
    uv = find_uv()
    if uv is None:
        return False, "không tìm thấy uv (PATH hoặc ~/.local/bin) để cài phụ thuộc mới"
    try:
        done = subprocess.run([uv, "sync", "--no-install-project"], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"uv sync: {exc}"
    return done.returncode == 0, (done.stdout + done.stderr).strip()[-2000:]


class Child:
    """One `mimions serve` process; its output is copied to the console and the log, the last lines kept."""

    def __init__(self, argv: list[str], env: dict[str, str], log_path: Path) -> None:
        self.tail: collections.deque[str] = collections.deque(maxlen=80)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.started = time.monotonic()
        self._reader = threading.Thread(target=self._pump, args=(self.proc.stdout,), daemon=True)
        self._reader.start()

    def _pump(self, stream: IO[bytes] | None) -> None:
        assert stream is not None
        for raw in stream:
            line = raw.decode("utf-8", errors="replace").rstrip()
            self.tail.append(line)
            with contextlib.suppress(OSError, ValueError):
                print(line, flush=True)
                self._log.write(line + "\n")
                self._log.flush()

    def wait(self) -> int:
        code = self.proc.wait()
        self._reader.join(timeout=5)
        self._log.close()
        return code

    def stop(self) -> None:
        kill_tree(self.proc.pid, wait_s=10)
        self.wait()

    def text(self) -> str:
        return "\n".join(self.tail)


class Supervisor:
    def __init__(
        self, args: argparse.Namespace, *, health_timeout_s: float = HEALTH_TIMEOUT_S, crash_delays_s: tuple[float, ...] = CRASH_DELAYS_S,
        restart_wait_s: float = RESTART_WAIT_S,
    ) -> None:  # fmt: skip
        self.settings = load_settings(Path(args.home) if args.home else None)
        self.data = self.settings.data_dir
        host = args.host or self.settings.web_host
        self.port = args.port or self.settings.web_port
        self.health_url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '127.0.0.1', 'localhost') else host}:{self.port}/healthz"
        self.base = [sys.executable, "-m", "mimions", *(["--home", args.home] if args.home else []), "serve",
                     *(["--host", args.host] if args.host else []), *(["--port", str(args.port)] if args.port else [])]
        self.browser = not args.no_browser
        self.env = {**os.environ, SUPERVISED_ENV: "1", "PYTHONIOENCODING": "utf-8"}
        self.health_timeout_s = health_timeout_s
        self.crash_delays_s = crash_delays_s
        self.restart_wait_s = restart_wait_s
        self.current: Child | None = None

    # ---- the marker the office leaves before a restart -----------------------------------------------------

    def marker(self) -> dict[str, Any] | None:
        path = self.data / MARKER
        if not path.exists():
            return None
        with contextlib.suppress(ValueError, OSError):
            return json.loads(path.read_text(encoding="utf-8"))
        return None

    def rollback(self, marker: dict[str, Any], reason: str) -> None:
        """Main back to the commit before the merge, only when it is still at the merge (nothing else moved it)."""
        repo, before, after = Path(marker.get("repo") or "."), str(marker.get("before") or ""), str(marker.get("after") or "")
        code, head = git(repo, "rev-parse", "HEAD")
        if not before or code != 0 or head.strip() != after:
            note = f"KHÔNG quay lui được (HEAD {head.strip()[:8]}, bản merge {after[:8]}, trước đó {before[:8] or '?'})"
        else:
            code, out = git(repo, "reset", "--keep", before)
            note = f"đã quay về {before[:8]}" if code == 0 else f"KHÔNG quay lui được: {out[-500:]}"
            if code == 0 and deps_changed(repo, before, after):
                ok, out = uv_sync(repo)
                note += "" if ok else f"; uv sync sau khi quay lui lỗi: {out[-500:]}"
        say(f"bản mới không chạy được: {note}")
        (self.data / RESULT).write_text(json.dumps({"rolled_back": True, "reason": f"{reason}\n\n{note}"}, ensure_ascii=False), encoding="utf-8")

    # ---- starting and watching -----------------------------------------------------------------------------

    def start(self) -> Child:
        argv = [*self.base, *([] if self.browser else ["--no-browser"])]
        self.browser = False  # the browser opens once, not at every restart
        (self.data / EXIT_REQUESTED).unlink(missing_ok=True)  # one left by an earlier process is not this one's
        self.current = Child(argv, self.env, self.data / "logs" / "serve.log")
        return self.current

    def exit_requested(self) -> tuple[int, float] | None:
        """(the exit code the office asked for, when it asked as a time.time()), or None while it has not."""
        path = self.data / EXIT_REQUESTED
        try:
            code = int(json.loads(path.read_text(encoding="utf-8")).get("code", RESTART_EXIT))
            return code, path.stat().st_mtime
        except (OSError, ValueError, AttributeError):
            return None

    def wait(self, child: Child) -> int:
        """The child's exit code. Once the office asked to exit it has restart_wait_s to do so; a process still alive
        after that (20/12 10:09: an index thread kept it 10 minutes) is killed with its tree, as if it had exited."""
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.proc.wait(timeout=POLL_S)
                return child.wait()
            asked = self.exit_requested()
            if asked is not None and time.time() - asked[1] > self.restart_wait_s:
                say(f"office xin thoát (mã {asked[0]}) nhưng sau {self.restart_wait_s:.0f}s vẫn chạy: dừng cả cây tiến trình")
                child.stop()
                return asked[0]

    def healthy(self, child: Child) -> bool:
        deadline = time.monotonic() + self.health_timeout_s
        while time.monotonic() < deadline:
            if child.proc.poll() is not None:
                return False
            with contextlib.suppress(OSError, ValueError), urllib.request.urlopen(self.health_url, timeout=3) as response:  # noqa: S310 (a loopback URL built above)
                if response.status == 200:
                    return True
            time.sleep(1)
        return False

    def run(self) -> int:
        crashes = 0
        updating = False  # this start runs code the office merged just before it asked for the restart
        while True:
            marker = self.marker() if updating else None
            if marker is not None:
                repo = Path(marker.get("repo") or ".")
                if deps_changed(repo, str(marker.get("before") or ""), str(marker.get("after") or "")):
                    say("phụ thuộc đổi: uv sync")
                    ok, out = uv_sync(repo)
                    if not ok:
                        self.rollback(marker, f"uv sync lỗi:\n{out}")
                        marker, updating = None, False
            child = self.start()
            if not self.healthy(child):
                if child.proc.poll() is None:
                    child.stop()
                code = child.wait() if child.proc.returncode is None else child.proc.returncode
                if marker is not None:
                    self.rollback(marker, f"office không lên trong {self.health_timeout_s:.0f}s (mã thoát {code}):\n{child.text()}")
                    updating = False
                    continue
            else:
                say(f"office đang chạy (pid {child.proc.pid})")
                code = self.wait(child)
            if code == RESTART_EXIT:
                say("office xin khởi động lại trên code mới")
                crashes, updating = 0, True
                continue
            updating = False
            if code == 0:
                say("office dừng")
                return 0
            crashes = 0 if time.monotonic() - child.started > STABLE_S else crashes + 1
            delay = self.crash_delays_s[min(crashes, len(self.crash_delays_s)) - 1] if crashes else self.crash_delays_s[0]
            say(f"office thoát với mã {code}; khởi động lại sau {delay:.0f}s")
            time.sleep(delay)


def supervise(args: argparse.Namespace) -> int:
    say(f"uv: {find_uv() or 'không thấy (chỉ cần khi phụ thuộc đổi)'}")
    supervisor = Supervisor(args)
    try:
        return supervisor.run()
    except KeyboardInterrupt:
        say("dừng")
        if supervisor.current is not None and supervisor.current.proc.poll() is None:
            supervisor.current.stop()
        return 130
