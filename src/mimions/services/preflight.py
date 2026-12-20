"""The check before a ticket run (AO-49): is the runtime signed in on this machine, and does its API answer?

A run that cannot work is never started: the ticket's wake is held (a sign-in wait, or the network wait of AO-36) and
NetworkWaitService checks again every network_probe_s. One answer per runtime is kept CACHE_S seconds for every ticket
run, and one check of a runtime runs at a time. The sign-in commands print the account (email, organization): their
output is read here and never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import claude_agent_sdk
import httpx

from mimions.core.agent_cli import find_cli
from mimions.domain import runtime_api
from mimions.domain.cli_agents import KIRO, CliProfile, profile_named
from mimions.domain.errors import OfficeError
from mimions.domain.run import WakeRequest
from mimions.domain.work import Ticket, TicketStatus
from mimions.ports.connection import ConnectorError
from mimions.services import doctor

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)
CACHE_S = 60.0  # one answer serves every ticket run of the runtime this long (AO-49 BR-2)
CHECK_TIMEOUT_S = doctor.CLI_TIMEOUT_S
SIGN_IN = "sign_in"
NO_CLI = "no_cli"  # the runtime's CLI is not installed on this machine (AO-70 BR-2)
NETWORK = "network"
WAITS_LIKE_SIGN_IN = frozenset({SIGN_IN, NO_CLI})
# the states of a CLI's card on the Kết nối page (AO-101)
CLI_NOT_INSTALLED = "not_installed"
CLI_SIGNED_OUT = "signed_out"
CLI_READY = "ready"
CLI_UNCHECKED = "unchecked"

RunCommand = Callable[[list[str], dict[str, str]], tuple[int, str]]


@dataclass(frozen=True)
class Readiness:
    """What stops a run of `runtime` now: `problem` is None when nothing does, else "sign_in", "no_cli" or "network"."""

    runtime: str
    problem: str | None = None
    api: str = ""
    detail: str = ""


def run_command(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    """(exit code, stdout) of a sign-in check, run without a shell; `env` goes on top of the office's own."""
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, errors="replace", stdin=subprocess.DEVNULL, env={**os.environ, **env} if env else None
    )
    return done.returncode, done.stdout


def claude_cli(configured: str | None) -> str | None:
    """The Claude CLI the runtime starts: the configured one, else the one bundled with the SDK, else PATH."""
    if configured:
        return configured
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if sys.platform == "win32" else "claude")
    return str(bundled) if bundled.is_file() else shutil.which("claude")


class Preflight:
    def __init__(self, office: Office, run: RunCommand = run_command, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.office = office
        self.run = run  # tests: a fake that answers like the CLI
        self.transport = transport  # tests: an httpx.MockTransport instead of the network
        self._known: dict[str, tuple[float, Readiness]] = {}  # runtime → (checked at, answer)
        self._locks: dict[str, asyncio.Lock] = {}

    async def check(self, runtime: str, now: float | None = None) -> Readiness:
        """Can a run of `runtime` ("Claude", a CLI's name, a provider's id) work now? `now`: seconds since the epoch, for tests."""
        now = time.time() if now is None else now
        async with self._locks.setdefault(runtime, asyncio.Lock()):
            checked_at, known = self._known.get(runtime, (0.0, None))
            if known is not None and now - checked_at < CACHE_S:
                return known
            found = await self._check(runtime)
            if known is None or known.problem != found.problem:
                log.info("preflight: %s %s %s", runtime, found.problem or "ready", found.detail)
            # whole seconds, like the wait times stored in wake_requests: a wait checked again exactly
            # network_probe_s after it began gets a fresh answer
            self._known[runtime] = (float(int(now)), found)
            return found

    def forget(self) -> None:
        """A person asked to run again ("Làm lại"), maybe right after signing in: the next run checks afresh."""
        self._known.clear()

    async def hold(self, wake: WakeRequest, ticket: Ticket, readiness: Readiness) -> None:
        """Hold the ticket's wake because the check failed, and say why on the ticket."""
        office = self.office
        now = datetime.now(UTC).replace(microsecond=0)
        next_check = now + timedelta(seconds=office.settings.network_probe_s)
        runtime = readiness.runtime
        if readiness.problem == SIGN_IN and office.providers.api_url(runtime) is not None:
            body = {"runtime": runtime, "since": now.isoformat()}
            note = (
                f"🔑 Chưa khởi lượt chạy: nhà cung cấp model của kết nối `{runtime}` từ chối API key ({readiness.detail}). Sửa API key "
                f"của kết nối `{runtime}` ở Cài đặt › Kết nối; office kiểm lại mỗi {int(office.settings.network_probe_s)} giây và tự chạy tiếp khi được nhận."
            )
        elif readiness.problem == NO_CLI:
            body = {"runtime": runtime, "since": now.isoformat()}
            note = (
                f"🧰 Chưa khởi lượt chạy: máy chạy office chưa cài {runtime} ({readiness.detail}). Mở terminal trên máy đó, cài bằng "
                f"`{runtime_api.install_command(runtime)}` rồi đăng nhập bằng `{runtime_api.sign_in_command(runtime)}`; office kiểm lại mỗi "
                f"{int(office.settings.network_probe_s)} giây và tự chạy tiếp khi đã có CLI."
            )
        elif readiness.problem == SIGN_IN:
            body = {"runtime": runtime, "since": now.isoformat()}
            note = (
                f"🔑 Chưa khởi lượt chạy: {runtime} trên máy chạy office chưa đăng nhập. Mở terminal trên máy đó, "
                f"{office.claude_login.sign_in_hint(runtime)}; office kiểm lại mỗi {int(office.settings.network_probe_s)} giây và tự chạy tiếp khi đã đăng nhập."
            )
        else:
            body = {"api": readiness.api, "since": now.isoformat()}
            note = f"⏳ Chờ mạng, thử lại lúc {next_check.astimezone():%H:%M}. Chưa khởi lượt chạy: không gọi được {readiness.api} ({readiness.detail})."
        key = SIGN_IN if readiness.problem == NO_CLI else readiness.problem or NETWORK  # a missing CLI waits like a sign-in
        await office.wakes.hold(wake.id, key, body, next_check.isoformat())
        if ticket.status != TicketStatus.TODO:
            # the waits keep only tickets in todo (network_wait.py): a ticket woken in review would be dropped
            try:
                await office.tickets.transition(ticket.id, TicketStatus.TODO, by="office")
            except OfficeError:
                log.warning("preflight: %s stays %s while it waits", ticket.key, ticket.status.value)
        await office.tickets.add_comment(ticket.id, note, author_kind="system", author_id=None)

    async def _check(self, runtime: str) -> Readiness:
        provider_api = self.office.providers.api_url(runtime)
        if provider_api is not None:
            return await self._provider_check(runtime, provider_api)
        profile = profile_named(runtime)
        if profile is not None and self._cli(profile) is None:
            return Readiness(runtime, NO_CLI, detail=f"{profile.executable} not found")
        if await self._signed_in(runtime) is False:
            return Readiness(runtime, SIGN_IN, detail="not signed in")
        if profile is None and self.office.claude_login.refused():
            # the CLI may say it is signed in with the token the API refused: only a new token lets runs start (AO-98)
            return Readiness(runtime, SIGN_IN, detail="token refused")
        api = runtime_api.api_url(runtime, self.office.settings.network_probe_urls, os.environ)
        if api is None:
            return Readiness(runtime)  # a CLI that calls whatever its settings say: no address to probe
        state, detail = await doctor.tls_probe(api, transport=self.transport)
        if state != "ok":
            return Readiness(runtime, NETWORK, api, detail)
        return Readiness(runtime, api=api, detail=detail)

    async def _provider_check(self, runtime: str, api: str) -> Readiness:
        """A model provider (AO-69): GET /models with the connection's key. A refused key waits like a sign-in, a road
        that is down or a 5xx like the network; anything else lets the run start and say what is wrong."""
        try:
            await self.office.providers.list_models(runtime)
        except ConnectorError as exc:
            if exc.kind in ("auth", "forbidden"):
                return Readiness(runtime, SIGN_IN, api, str(exc))
            if exc.kind == "network":
                return Readiness(runtime, NETWORK, api, str(exc))
            return Readiness(runtime, api=api, detail=str(exc))
        return Readiness(runtime, api=api)

    async def _signed_in(self, runtime: str) -> bool | None:
        """True / False, or None when this machine cannot tell (no CLI, an older CLI, the check failed): the run starts."""
        argv = self._sign_in_argv(runtime)
        if argv is None:
            return None
        # Claude with the office's own token asks the office's config folder, never the owner's ~/.claude (AO-98)
        env = self.office.claude_login.env() if profile_named(runtime) is None else {}
        try:
            code, out = await asyncio.to_thread(self.run, argv, env)
        except (OSError, subprocess.SubprocessError) as exc:
            log.info("preflight: %s sign-in check did not run (%s)", runtime, type(exc).__name__)
            return None
        if profile_named(runtime) is not None:
            return code == 0
        try:
            status = json.loads(out)
        except ValueError:
            return None  # a CLI without `auth status` prints its help, not JSON
        logged_in = status.get("loggedIn") if isinstance(status, dict) else None
        return logged_in if isinstance(logged_in, bool) else None

    async def cli_state(self, profile: CliProfile) -> str:
        """What the Kết nối page shows of one CLI (AO-101 AC-9): "not_installed", "signed_out", "ready", or "unchecked"
        when the CLI has no sign-in check (or the check could not run)."""
        if self._cli(profile) is None:
            return CLI_NOT_INSTALLED
        signed_in = await self._signed_in(profile.name)
        if signed_in is None:
            return CLI_UNCHECKED
        return CLI_READY if signed_in else CLI_SIGNED_OUT

    def _cli(self, profile: CliProfile) -> str | None:
        """Where the runtime's CLI is on this machine (Kiro: kiro_cli_path first), None when it is not installed."""
        return find_cli(profile, self.office.settings.kiro_cli_path if profile == KIRO else None)

    def _sign_in_argv(self, runtime: str) -> list[str] | None:
        settings = self.office.settings
        profile = profile_named(runtime)
        if profile is not None:
            if not profile.sign_in_check:
                return None  # a CLI with no sign-in check: the run starts and a sign-in error waits then (AO-70 Q3)
            command, *args = profile.sign_in_check
            path = self._cli(profile) if command == profile.executable else shutil.which(command)
            return [path, *args] if path else None
        if os.environ.get("ANTHROPIC_API_KEY") or self.office.claude_login.api_key() is not None:
            return None  # signed in with a key (the machine's or the office's): `loggedIn` says nothing about it
        path = claude_cli(settings.claude_cli_path)
        return [path, "auth", "status"] if path else None
