"""Tickets waiting for the network (AO-36): a turn that failed for the network after every retry holds its wake
(WakeService.wait_network). This loop probes the API address of each runtime once for all the tickets that wait on
it: reached → the wakes are due now; not reached → the next probe in network_probe_s; waiting longer than
network_wait_max_s → a person is asked. A ticket a person paused or moved meanwhile no longer waits. Tickets waiting
for a sign-in (AO-49) go the same way, one check per runtime through Preflight."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from mimions.domain import runtime_api
from mimions.domain.run import WakeRequest
from mimions.domain.work import TicketStatus
from mimions.services import doctor, preflight

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)
TICK_S = 5.0  # how often the loop looks for a probe that is due (each address is probed every network_probe_s)


class NetworkWaitService:
    def __init__(self, office: Office, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.office = office
        self.transport = transport  # tests: an httpx.MockTransport instead of the network
        self._reached: dict[str, bool] = {}  # address → last probe answer, logged only when it changes

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            with contextlib.suppress(Exception):
                await self.poll()

    async def poll(self, now: datetime | None = None) -> list[str]:
        """One pass. Returns what happened, e.g. ["https://api.anthropic.com reached: 2 ticket(s)"]."""
        office = self.office
        now = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)  # stored times are UTC, compared as text
        groups: dict[str, list[WakeRequest]] = {}
        for wake in await office.wakes.network_waits():
            ticket = await office.tickets.get(wake.ticket_id or 0)
            if ticket.paused or ticket.status != TicketStatus.TODO:
                await office.wakes.drop_network(ticket.id, f"ticket is {'paused' if ticket.paused else ticket.status.value}")
                continue
            groups.setdefault(wake.payload["network"]["api"], []).append(wake)
        events: list[str] = []
        for api, wakes in groups.items():
            if all(datetime.fromisoformat(w.not_before or now.isoformat()) > now for w in wakes):
                continue  # no probe due for this address yet
            state, detail = await doctor.tls_probe(api, transport=self.transport)
            reached = state == "ok"
            if self._reached.get(api) != reached:
                log.info("network wait: %s %s (%s)", api, "reached" if reached else "not reached", detail)
                self._reached[api] = reached
            if reached:
                await office.wakes.release_network([w.id for w in wakes])
                office.scheduler.kick()
                events.append(f"{api} reached: {len(wakes)} ticket(s)")
                continue
            events += await self._still_down(api, detail, wakes, now)
        return events + await self._sign_in_poll(now)

    async def _sign_in_poll(self, now: datetime) -> list[str]:
        """Tickets waiting for a sign-in (AO-49): one check per runtime, like one probe per address above."""
        office = self.office
        groups: dict[str, list[WakeRequest]] = {}
        for wake in await office.wakes.sign_in_waits():
            ticket = await office.tickets.get(wake.ticket_id or 0)
            if ticket.paused or ticket.status != TicketStatus.TODO:
                await office.wakes.drop_sign_in(ticket.id, f"ticket is {'paused' if ticket.paused else ticket.status.value}")
                continue
            groups.setdefault(wake.payload["sign_in"]["runtime"], []).append(wake)
        events: list[str] = []
        for runtime, wakes in groups.items():
            if all(datetime.fromisoformat(w.not_before or now.isoformat()) > now for w in wakes):
                continue  # no check due for this runtime yet
            # no check to ask (preflight_enabled false, or a runtime given by a test): the next run tells
            readiness = await office.preflight.check(runtime, now.timestamp()) if office.preflight is not None else None
            if readiness is None or readiness.problem not in preflight.WAITS_LIKE_SIGN_IN:
                await office.wakes.release_sign_in([w.id for w in wakes])
                office.scheduler.kick()
                events.append(f"{runtime} signed in: {len(wakes)} ticket(s)")
                continue
            events += await self._still_signed_out(runtime, wakes, now, missing=readiness.problem == preflight.NO_CLI)
        return events

    async def _still_signed_out(self, runtime: str, wakes: list[WakeRequest], now: datetime, *, missing: bool) -> list[str]:
        """`missing`: the runtime's CLI is not installed (AO-70), else it is not signed in."""
        office = self.office
        limit = timedelta(seconds=office.settings.network_wait_max_s)
        late = [w for w in wakes if now - datetime.fromisoformat(w.payload["sign_in"]["since"]) >= limit]
        for wake in late:
            ticket_id = wake.ticket_id or 0
            await office.wakes.drop_sign_in(ticket_id, "waited for a sign-in too long")
            hours = int(limit.total_seconds() // 3600)
            command = runtime_api.sign_in_command(runtime)
            reason = f"đã chờ đăng nhập {runtime} quá {hours} giờ mà vẫn chưa đăng nhập; trên máy chạy office, bạn {office.claude_login.sign_in_hint(runtime)} rồi bấm Thử lại"
            if missing:
                install = runtime_api.install_command(runtime)
                reason = f"đã chờ cài {runtime} quá {hours} giờ mà máy chạy office vẫn chưa có; bạn cài bằng `{install}`, đăng nhập bằng `{command}` rồi bấm Thử lại"
            await office.tickets.force_status(ticket_id, TicketStatus.IN_REVIEW, by_name="Office", reason=reason)
        waiting = [w.id for w in wakes if w not in late]
        next_check = (now + timedelta(seconds=office.settings.network_probe_s)).isoformat()
        await office.wakes.delay_network(waiting, next_check)
        state = "not installed" if missing else "not signed in"
        return [f"{runtime} {state}: {len(waiting)} waiting, {len(late)} to a person"]

    async def _still_down(self, api: str, detail: str, wakes: list[WakeRequest], now: datetime) -> list[str]:
        office = self.office
        limit = timedelta(seconds=office.settings.network_wait_max_s)
        late = [w for w in wakes if now - datetime.fromisoformat(w.payload["network"]["since"]) >= limit]
        for wake in late:
            ticket_id = wake.ticket_id or 0
            await office.wakes.drop_network(ticket_id, "waited for the network too long")
            hours = int(limit.total_seconds() // 3600)
            reason = f"chờ mạng quá {hours} giờ mà vẫn không gọi được {api} ({detail}); bạn kiểm tra mạng rồi bấm Thử lại"
            await office.tickets.force_status(ticket_id, TicketStatus.IN_REVIEW, by_name="Office", reason=reason)
        waiting = [w.id for w in wakes if w not in late]
        next_probe = (now + timedelta(seconds=office.settings.network_probe_s)).isoformat()
        await office.wakes.delay_network(waiting, next_probe)
        return [f"{api} not reached: {len(waiting)} waiting, {len(late)} to a person"]
