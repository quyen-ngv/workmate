"""Clock for work without the LLM: starts automations whose time has come."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mimions.app import Office

log = logging.getLogger(__name__)


async def run_skill_curator(office: Office, every_s: float = 24 * 3600) -> None:
    """Archive the skills the AI wrote and stopped using: once at start, then every 24 hours."""
    while True:
        try:
            for ref in await office.skills.curate():
                log.info("archived skill %s/%s", ref.owner, ref.name)
        except Exception:
            log.exception("skill curation failed")
        await asyncio.sleep(every_s)


async def run_timers(office: Office, every_s: float = 15.0) -> None:
    while True:
        try:
            await office.automations.run_due()
        except Exception:
            log.exception("timer tick failed")
        await asyncio.sleep(every_s)
