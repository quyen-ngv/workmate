from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest

from minions.core.events import EventBus
from minions.domain.org import Position
from minions.services.org import OrgService
from minions.services.tickets import TicketService
from minions.services.wakes import WakeService
from minions.store import Database

from . import seed


@pytest.fixture(scope="session", autouse=True)
def _outside_an_office_run() -> Iterator[None]:
    """The suite run by Minions on its own repository inherits what the office sets for the AI's commands
    (engine/executor.py: the commit author, Node's certificate authorities); tests that check those would fail."""
    with pytest.MonkeyPatch.context() as mp:
        for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "NODE_EXTRA_CA_CERTS"):
            mp.delenv(name, raising=False)
        yield


@pytest.fixture(scope="session", autouse=True)
def _seed_templates(tmp_path_factory) -> None:
    """Templates of this test process (one per xdist worker) live in its own basetemp."""
    seed.templates_dir = tmp_path_factory.mktemp("templates")


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    database = Database(seed.seed_db(tmp_path / "test.db"))
    await database.open()
    yield database
    await database.close()


@pytest.fixture
def bus() -> EventBus:
    return EventBus()


@pytest.fixture
def org(db: Database) -> OrgService:
    return OrgService(db)


@pytest.fixture
def wakes(db: Database) -> WakeService:
    return WakeService(db)


@pytest.fixture
def tickets(db: Database, wakes: WakeService, bus: EventBus) -> TicketService:
    return TicketService(db, wakes, bus)


@pytest.fixture
async def dev_position(org: OrgService) -> Position:
    return await org.create_position(name="dev", title="Developer")
