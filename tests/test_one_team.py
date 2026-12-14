"""The office works as one team: whatever names no team belongs to THE team. Nobody is registered: anyone may
approve anything, and the history keeps who approved and when."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.team import LOCAL_OWNER_ID
from mimions.domain.work import ProjectAccess

from .fakes import FakeRuntime
from .seed import seed_db


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


async def test_tickets_and_repositories_belong_to_the_one_team(office: Office) -> None:
    team_id = await office.teams.default_team_id(create=True)
    ticket = await office.tickets.create("Hạn mức hoàn tiền", description="x")
    assert ticket.team_id == team_id, "a ticket that names no team is the team's"
    started = await office.stages.start(ticket.id, template="code", by="user")
    assert started.team_id == team_id

    project = await office.projects.create("Shop", path=None, access=ProjectAccess.READ_ONLY)
    assert project.team_id == team_id

    await office.db.execute("UPDATE tickets SET team_id = NULL WHERE id = ?", (ticket.id,))  # saved before the team existed
    assert await office.teams.adopt_orphans() >= 1 and (await office.tickets.get(ticket.id)).team_id == team_id


async def test_a_person_is_just_a_name(office: Office) -> None:
    assert await office.teams.name_of(LOCAL_OWNER_ID) == "Owner" and await office.teams.name_of(None) == "Owner"
    assert await office.teams.name_of("Lan Nguyễn") == "Lan Nguyễn", "a name nobody registered is shown as it is"
    await office.db.execute("INSERT INTO users(id, name, created_at) VALUES ('u-1', 'Minh', '2026-01-01')")  # an id written before people were names
    assert await office.teams.name_of("u-1") == "Minh"


async def test_every_gate_needs_one_approval_from_anyone(office: Office) -> None:
    ticket = await office.tickets.create("T")
    for gate in ("requirement", "design", "proposal", "env_access"):
        assert set((await office.teams.gate_policy(ticket, gate)).model_dump()) == {"external", "show"}
    assert (await office.teams.gate_policy(ticket, "merge")).external, "how a gate is resolved (a PR merged) is not a choice"
