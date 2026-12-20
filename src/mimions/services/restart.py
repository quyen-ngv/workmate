"""Restart the office when it is idle, at a person's request (AO-41).

A person asks from Settings or with `mimions restart --graceful`: no new ticket run starts (a chat is still answered),
the runs in progress finish, then the office exits with RESTART_EXIT and `mimions supervise` starts it again on the
code on disk. Past the wait limit nothing is cut: the page asks the person to wait longer or cut now. Cutting now
(also `mimions restart` without --graceful) comments on each ticket whose run is cut and queues a recovery wake, so
the next turn picks up where it stopped (the recovery note of AO-35). The wait lives in this process only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from mimions.domain.errors import Conflict
from mimions.domain.run import WakeSource
from mimions.services.selfimprove import RESTART_EXIT, supervised

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)

HOLD = "khởi động lại theo yêu cầu"  # the scheduler's hold while a person's restart waits
CUT_NOTE = "⏹ Lượt đang chạy bị cắt do khởi động lại office. Lượt sau làm tiếp từ điểm dừng."
NOT_SUPERVISED = "Office không chạy dưới `mimions supervise`: chạy office bằng mimions supervise để dùng"
NOTHING_PENDING = "không có lần khởi động lại nào đang chờ"


class RestartService:
    def __init__(self, office: Office, clock: Callable[[], float] = time.time) -> None:
        self.office = office
        self.clock = clock
        self._since: float | None = None
        self._deadline = 0.0
        self._shown: tuple[int, bool] | None = None  # (runs waited for, overdue) last published

    def status(self) -> dict[str, Any]:
        """What the page and the CLI show: supervised, the wait limit and, while waiting, the runs left and the deadline."""
        out: dict[str, Any] = {"supervised": supervised(), "wait_min": self.office.settings.restart_wait_min, "pending": self._since is not None}
        if self._since is not None:
            out.update(since=self._since, deadline=self._deadline, waiting=len(self.office.scheduler.busy()), overdue=self.clock() >= self._deadline)
        return out

    async def request(self, *, graceful: bool) -> dict[str, Any]:
        """Wait for the runs in progress (graceful) or restart now, cutting them.

        Raises:
            Conflict: the office does not run under `mimions supervise`, or a graceful restart already waits.
        """
        if not supervised():
            raise Conflict(NOT_SUPERVISED)
        if not graceful:
            await self._cut()
            return self.status()
        if self._since is not None:
            raise Conflict("Office đã đang chờ để khởi động lại")
        self._since = self.clock()
        self._deadline = self._since + self._wait_s()
        self.office.scheduler.hold = HOLD
        log.info("restart asked: waiting for %d run(s)", len(self.office.scheduler.busy()))
        self._publish()
        return self.status()

    async def extend(self) -> dict[str, Any]:
        """Wait one more limit from now ("Chờ thêm N phút")."""
        if self._since is None:
            raise Conflict(NOTHING_PENDING)
        self._deadline = self.clock() + self._wait_s()
        self._publish()
        return self.status()

    async def cancel(self) -> dict[str, Any]:
        if self._since is None:
            raise Conflict(NOTHING_PENDING)
        self._since = None
        if self.office.scheduler.hold == HOLD:
            self.office.scheduler.hold = None
        self.office.scheduler.kick()
        log.info("restart cancelled")
        self._publish()
        return self.status()

    async def tick(self) -> None:
        if self._since is None:
            return
        if self.office.scheduler.hold is None:
            self.office.scheduler.hold = HOLD  # self-improvement released its own hold, which had replaced this one
        state = self.status()
        if state["waiting"] == 0:
            log.info("restart: no run in progress, exiting for the supervisor")
            self.office.request_exit(RESTART_EXIT)
            return
        if state["overdue"] and not (self._shown or (0, False))[1]:
            log.info("restart: %d run(s) still in progress past the wait limit", state["waiting"])
        if (state["waiting"], state["overdue"]) != self._shown:
            self._publish()

    async def run_forever(self, every_s: float = 2.0) -> None:
        while not self.office.exit_requested.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("restart tick failed")
            await asyncio.sleep(every_s)

    async def cut_runs(self) -> None:
        """Before an exit: each ticket whose run is cut is told so and woken again with the recovery note."""
        office = self.office
        for item in office.scheduler.busy():
            if item["ticket_id"] is None:
                continue
            await office.tickets.add_comment(item["ticket_id"], CUT_NOTE, author_kind="system", author_id=None)
            await office.wakes.enqueue(item["actor_id"], WakeSource.MANUAL, ticket_id=item["ticket_id"], payload={"recovery": True})
        log.info("restart: cutting %d run(s)", len(office.scheduler.busy()))

    async def _cut(self) -> None:
        self.office.scheduler.hold = HOLD
        await self.cut_runs()
        self.office.request_exit(RESTART_EXIT)

    def _wait_s(self) -> float:
        return self.office.settings.restart_wait_min * 60

    def _publish(self) -> None:
        state = self.status()
        self._shown = (state["waiting"], state["overdue"]) if state["pending"] else None
        self.office.bus.publish("office.restart", **state)
