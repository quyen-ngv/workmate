"""Lifecycle of the skills an AI wrote: usage counts, stale, archive (never delete), restore, pin (SELF-4)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from minions.__main__ import cmd_skills
from minions.domain.errors import NotFound, OfficeError
from minions.domain.knowledge import SkillRef, SkillScope
from minions.domain.org import Actor, Position
from minions.engine import prompt_pack
from minions.engine.context import system_prompt
from minions.engine.timers import run_skill_curator
from minions.services.skills import SkillError
from minions.tools.knowledge_tools import skill_list, skill_read
from minions.tools.registry import ToolCtx, ToolError

from .test_telegram import FakeBot, bind, bot, hire, office  # noqa: F401  (fixtures)
from .test_telegram_menu import last_text, press, say

START = datetime(2026, 1, 1, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.t = START

    def __call__(self) -> datetime:
        return self.t

    def advance(self, days: float) -> None:
        self.t += timedelta(days=days)


def aref(name: str = "release", owner: str = "Minh") -> SkillRef:
    return SkillRef(scope=SkillScope.ACTOR, owner=owner, name=name)


@pytest.fixture
def clock(office) -> Clock:  # noqa: F811
    c = Clock()
    office.skills.now = c
    return c


async def setup(office) -> tuple[Actor, Position, ToolCtx]:  # noqa: F811
    minh = await hire(office, "dev", "Minh")
    pos = await office.org.get_position(minh.position_id)
    return minh, pos, ToolCtx(office=office, actor=minh, position=pos, run_id="r1")


async def write(office, name: str = "release", owner: str = "Minh", files: dict[str, str] | None = None) -> SkillRef:  # noqa: F811
    ref = aref(name, owner)
    await office.skills.save(ref, f"Mô tả {name}", f"Nội dung {name}", author=owner)
    for path, text in (files or {}).items():
        await office.skills.save_file(ref, path, text, author=owner)
    return ref


def commits(office) -> int:  # noqa: F811
    out = subprocess.run(["git", "-C", str(office.skills.root), "rev-list", "--count", "HEAD"], capture_output=True, text=True).stdout
    return int(out.strip() or 0)


async def usage(office, ref: SkillRef) -> dict[str, Any] | None:  # noqa: F811
    return await office.db.fetchone("SELECT * FROM skill_usage WHERE scope=? AND owner=? AND name=?", (ref.scope.value, ref.owner, ref.name))


# ---- counting ---------------------------------------------------------------------------------------


async def test_ac1_reads_and_saves_are_counted_and_reads_make_no_commit(office, clock):
    minh, _, ctx = await setup(office)
    ref = await write(office, files={"notes.md": "n"})
    before = commits(office)
    row = await usage(office, ref)
    assert row["patch_count"] == 2 and row["view_count"] == 0  # the save and the sub-file save
    clock.advance(1)
    await skill_read({"name": "release"}, ctx)
    await skill_read({"name": "release", "file": "notes.md"}, ctx)
    assert commits(office) == before
    clock.advance(1)
    await office.skills.save(ref, "Mô tả mới", "Nội dung mới", author="Minh")
    row = await usage(office, ref)
    assert row["view_count"] == 2 and row["patch_count"] == 3
    assert row["last_viewed_at"] == (START + timedelta(days=1)).isoformat(timespec="seconds")
    assert row["last_patched_at"] == (START + timedelta(days=2)).isoformat(timespec="seconds")


async def test_ac2_reading_a_missing_skill_makes_no_usage_row(office, clock):
    _, _, ctx = await setup(office)
    with pytest.raises(ToolError):
        await skill_read({"name": "nope"}, ctx)
    assert await office.db.fetchall("SELECT * FROM skill_usage") == []


async def test_ac3_a_failing_usage_write_does_not_break_skill_read(office, clock, caplog):
    _, _, ctx = await setup(office)
    await write(office)
    await office.db.execute("DROP TABLE skill_usage")
    with caplog.at_level(logging.WARNING, logger="minions.services.skills"):
        text = await skill_read({"name": "release"}, ctx)
    assert "Nội dung release" in text
    assert [r for r in caplog.records if r.levelno == logging.WARNING and "skill usage" in r.getMessage()]


# ---- stale ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("days", "state"), [(13, "active"), (14, "active"), (15, "stale")])
async def test_ac4_stale_after_more_than_14_days_and_still_readable(office, clock, days, state):
    minh, pos, ctx = await setup(office)
    await write(office)
    clock.advance(days)
    [skill] = office.skills.for_actor(minh, pos)
    assert skill.state == state
    listing = await skill_list({}, ctx)
    assert (f"[cũ: {days} ngày chưa dùng]" in listing) == (state == "stale")
    assert "Nội dung release" in await skill_read({"name": "release"}, ctx)


async def test_ac4_stale_days_zero_turns_the_label_off(office, clock):
    office.skills.stale_days = 0
    minh, pos, _ = await setup(office)
    await write(office)
    clock.advance(90)
    assert office.skills.for_actor(minh, pos)[0].state == "active"


# ---- archive ----------------------------------------------------------------------------------------


async def test_ac5_curate_archives_only_after_30_days_keeping_every_file(office, clock):
    minh, pos, ctx = await setup(office)
    await write(office, "old", files={"sub/a.md": "a"})
    await write(office, "edge")
    clock.advance(30)
    assert await office.skills.curate() == []
    clock.advance(1)
    await skill_read({"name": "edge"}, ctx)  # a read restarts the clock
    before = commits(office)
    archived = await office.skills.curate()
    assert [r.name for r in archived] == ["old"]
    root = office.skills.root
    assert (root / ".archive/actors/Minh/old/SKILL.md").exists() and (root / ".archive/actors/Minh/old/sub/a.md").exists()
    assert not (root / "actors/Minh/old").exists()
    assert commits(office) == before + 1
    msg = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%s"], capture_output=True, text=True, encoding="utf-8").stdout
    assert "archive skill actors/Minh/old (31 ngày không dùng)" in msg
    assert [s.ref.name for s in office.skills.list()] == ["edge"]
    assert [s.ref.name for s in office.skills.for_actor(minh, pos)] == ["edge"]
    assert "old" not in await skill_list({}, ctx)


async def test_ac5_archiving_publishes_skill_archived(office, clock):
    await setup(office)
    await write(office)
    seen: list[str] = []
    office.bus.publish = lambda name, /, **data: seen.append(name)  # type: ignore[method-assign]
    clock.advance(31)
    await office.skills.curate()
    assert "skill.archived" in seen


async def test_ac6_only_unpinned_actor_skills_are_archived(office, clock):
    minh, _, _ = await setup(office)
    s = office.skills
    await s.save(SkillRef(scope=SkillScope.SHARED, name="shared-one"), "d", "b", author="user")
    await s.save(SkillRef(scope=SkillScope.POSITION, owner="dev", name="pos-one"), "d", "b", author="user")
    pinned = await write(office, "pinned-one")
    await write(office, "plain-one")
    await s.pin(pinned)
    clock.advance(100)
    assert [r.name for r in await s.curate()] == ["plain-one"]
    assert {(k.ref.scope.value, k.ref.name, k.state) for k in s.list()} == {
        ("shared", "shared-one", "active"),
        ("position", "pos-one", "active"),
        ("actor", "pinned-one", "active"),
    }


async def test_ac4_days_are_whole_days_rounded_down(office, clock):
    minh, pos, _ = await setup(office)
    await write(office)
    clock.advance(14.9)
    [skill] = office.skills.for_actor(minh, pos)
    assert skill.state == "active" and skill.idle_days == 14
    clock.advance(15.9 - 14.9 + 15)  # 30.9 days
    assert await office.skills.curate() == []
    clock.advance(0.2)  # 31.1 days
    assert len(await office.skills.curate()) == 1


async def test_ac14_a_pin_made_by_another_process_is_seen_by_the_next_curate(office, clock):
    await setup(office)
    ref = await write(office)
    clock.advance(40)
    await office.db.execute("UPDATE skill_usage SET pinned=1 WHERE name=?", (ref.name,))  # what the CLI process does
    assert await office.skills.curate() == []


async def test_ac5_when_the_usage_write_fails_the_skill_stays_where_it_was(office, clock):
    minh, pos, _ = await setup(office)
    await write(office)
    clock.advance(40)
    await office.db.execute("CREATE TRIGGER no_archive BEFORE UPDATE ON skill_usage BEGIN SELECT RAISE(ABORT, 'locked'); END")
    assert await office.skills.curate() == []
    assert (office.skills.root / "actors/Minh/release/SKILL.md").exists()
    assert [s.ref.name for s in office.skills.for_actor(minh, pos)] == ["release"]


async def test_ac7_archive_days_zero_archives_nothing_but_skill_is_stale(office, clock):
    office.skills.archive_days = 0
    minh, pos, _ = await setup(office)
    await write(office)
    clock.advance(100)
    assert await office.skills.curate() == []
    assert office.skills.for_actor(minh, pos)[0].state == "stale"


async def test_ac8_a_skill_without_usage_row_gets_one_and_stays(office, clock):
    minh, pos, _ = await setup(office)
    ref = await write(office)
    await office.db.execute("DELETE FROM skill_usage")
    await office.skills.load()  # as if the skill predates the migration
    clock.advance(200)
    assert await office.skills.curate() == []
    row = await usage(office, ref)
    assert row["created_at"] == clock().isoformat(timespec="seconds")
    assert office.skills.for_actor(minh, pos)[0].state == "active"
    clock.advance(10)
    assert office.skills.for_actor(minh, pos)[0].idle_days == 10  # a new skill is aged from created_at


async def test_ac9_curate_twice_changes_nothing_the_second_time(office, clock):
    await setup(office)
    await write(office)
    clock.advance(40)
    assert len(await office.skills.curate()) == 1
    before = commits(office)
    assert await office.skills.curate() == []
    assert commits(office) == before


async def test_ac10_an_existing_archive_folder_is_not_overwritten(office, clock):
    await setup(office)
    await write(office)
    clock.advance(40)
    await office.skills.curate()
    await write(office)  # same name again, then idle again
    clock.advance(40)
    await office.skills.curate()
    base = office.skills.root / ".archive/actors/Minh"
    assert sorted(p.name for p in base.iterdir()) == ["release", f"release-{clock().strftime('%Y%m%d')}"]
    assert len(office.skills.archived()) == 2


# ---- restore ----------------------------------------------------------------------------------------


async def test_ac11_restore_brings_the_skill_back_active_and_read_now(office, clock):
    minh, pos, ctx = await setup(office)
    await write(office, files={"sub/a.md": "a"})
    clock.advance(40)
    await office.skills.curate()
    [archived] = office.skills.archived()
    assert archived.state == "archived" and archived.archived_at
    await office.skills.restore(aref())
    [skill] = office.skills.for_actor(minh, pos)
    assert skill.state == "active" and skill.idle_days == 0 and office.skills.archived() == []
    assert "release" in await skill_list({}, ctx)
    row = await usage(office, aref())
    assert row["archived_at"] is None and row["last_viewed_at"] == clock().isoformat(timespec="seconds")
    assert (office.skills.root / "actors/Minh/release/sub/a.md").exists()


async def test_ac11_restore_refuses_when_the_name_is_taken_and_overwrites_nothing(office, clock):
    await setup(office)
    await write(office)
    clock.advance(40)
    await office.skills.curate()
    await office.skills.save(aref(), "Mới", "Bản mới", author="Minh")
    with pytest.raises(SkillError) as err:
        await office.skills.restore(aref())
    assert err.value.code == 422
    assert office.skills.get(aref()).body == "Bản mới"
    assert (office.skills.root / ".archive/actors/Minh/release/SKILL.md").exists()


async def test_ac11_restore_of_an_unknown_name_is_not_found(office, clock):
    await setup(office)
    with pytest.raises(NotFound):
        await office.skills.restore(aref("ghost"))


async def test_ac12_reading_an_archived_skill_says_it_is_archived(office, clock):
    _, _, ctx = await setup(office)
    await write(office)
    clock.advance(40)
    await office.skills.curate()
    with pytest.raises(ToolError, match=r"đã lưu trữ ngày 2026-02-10, nhờ người khôi phục"):
        await skill_read({"name": "release"}, ctx)


# ---- prompts ----------------------------------------------------------------------------------------


async def test_ac13_prompts_list_active_before_stale_and_hide_archived(office, clock):
    minh, pos, _ = await setup(office)
    await write(office, "aaa-old")
    await write(office, "gone")
    clock.advance(20)
    await write(office, "zzz-fresh")
    await office.skills.pin(aref("gone"))
    await office.skills.pin(aref("gone"), False)
    clock.advance(12)  # aaa-old and gone: 32 days idle (stale); zzz-fresh: 12
    await office.skills.curate()  # archives gone and aaa-old
    await write(office, "aaa-old")  # a new one under an archived name stays active
    clock.advance(0)
    skills = office.skills.for_actor(minh, pos)
    clock.advance(0)
    prompt = system_prompt(pos, minh, language="Vietnamese", skills=skills)
    assert "gone:" not in prompt
    stale = office.skills.for_actor(minh, pos)
    assert [s.ref.name for s in stale] == ["aaa-old", "zzz-fresh"]

    # an active skill listed after a stale one in the input still comes first in the output
    mixed = [
        s.model_copy(update={"state": "stale", "idle_days": 20}) if s.ref.name == "aaa-old" else s for s in stale
    ]
    text = system_prompt(pos, minh, language="Vietnamese", skills=mixed)
    assert text.index("zzz-fresh:") < text.index("aaa-old:") and "aaa-old: Mô tả aaa-old (cũ 20 ngày)" in text
    gone = stale[0].model_copy(update={"state": "archived"})
    assert "aaa-old:" not in system_prompt(pos, minh, language="Vietnamese", skills=[gone])


async def test_ac13_prompt_pack_lists_active_before_stale(office, clock):
    minh, pos, _ = await setup(office)
    await write(office, "aaa-old")
    await write(office, "zzz-fresh")
    skills = [
        s.model_copy(update={"state": "stale", "idle_days": 20}) if s.ref.name == "aaa-old" else s
        for s in office.skills.for_actor(minh, pos)
    ]
    from minions.domain.run import WakeRequest, WakeSource
    from minions.domain.stage import StageRun, default_templates
    from minions.domain.work import Ticket

    template = default_templates()["code"]
    stage = template.stage("build")
    built = prompt_pack.build(
        actor=minh, ticket=Ticket(id=1, key="SI-3", title="t"), template=template, stage=stage,
        stage_run=StageRun(id=1, ticket_id=1, stage="build", attempt=1, started_at=""), language="Vietnamese",
        team_name=None, project_line="", dossier="", guidelines=[], memories=[], skills=skills,
        wake=WakeRequest(id=1, actor_id=minh.id, source=WakeSource.ASSIGNMENT), resumed=False, answered=[],
        new_comments=[], changes=[], office_runs_tests=True,
    )
    text = built.parts["known"]
    assert text.index("zzz-fresh:") < text.index("aaa-old:") and "(cũ 20 ngày)" in text


# ---- pin --------------------------------------------------------------------------------------------


async def test_ac14_pin_and_unpin_and_curate_skips_a_pinned_skill(office, clock):
    await setup(office)
    ref = await write(office)
    assert (await office.skills.pin(ref)).pinned is True
    clock.advance(100)
    assert await office.skills.curate() == []
    assert (await office.skills.pin(ref, False)).pinned is False
    assert len(await office.skills.curate()) == 1


async def test_ac14_pin_refuses_other_scopes_and_unknown_skills(office, clock):
    await setup(office)
    await office.skills.save(SkillRef(scope=SkillScope.SHARED, name="shared-one"), "d", "b", author="user")
    with pytest.raises(SkillError):
        await office.skills.pin(SkillRef(scope=SkillScope.SHARED, name="shared-one"))
    with pytest.raises(NotFound):
        await office.skills.pin(aref("ghost"))


# ---- CLI --------------------------------------------------------------------------------------------


def ns(action: str, name: str | None = None, owner: str | None = "Minh") -> argparse.Namespace:
    return argparse.Namespace(action=action, name=name, owner=owner)


async def test_ac15_cli_list_pin_unpin_restore_in_vietnamese(office, clock, capsys):
    await setup(office)
    await write(office, "keep")
    await write(office, "drop")
    clock.advance(20)
    await cmd_skills(office, ns("list"))
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("actor/Minh · keep · cũ 20 ngày · 0 lượt đọc · dùng lần cuối 2026-01-01") for line in lines)
    await cmd_skills(office, ns("pin", "keep"))
    assert "Đã ghim skill 'keep'" in capsys.readouterr().out
    await cmd_skills(office, ns("list"))
    assert "ghim" in capsys.readouterr().out
    await cmd_skills(office, ns("unpin", "keep"))
    assert "Đã bỏ ghim skill 'keep'" in capsys.readouterr().out
    clock.advance(20)
    await office.skills.curate()
    await cmd_skills(office, ns("list"))
    assert "đã lưu trữ" in capsys.readouterr().out
    await cmd_skills(office, ns("restore", "drop"))
    assert "Đã khôi phục skill 'drop' của Minh." in capsys.readouterr().out
    with pytest.raises(OfficeError):
        await cmd_skills(office, ns("restore"))


# ---- background loop --------------------------------------------------------------------------------


async def test_ac16_office_start_creates_the_skills_curate_task(office):
    await office.start(schedule=True)
    assert "skills-curate" in [t.get_name() for t in office._tasks]


async def test_ac16_a_failed_pass_is_logged_and_the_loop_goes_on(office, clock, caplog):
    await setup(office)
    calls = 0

    async def curate() -> list[SkillRef]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return []

    office.skills.curate = curate  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        task = asyncio.create_task(run_skill_curator(office, every_s=0.01))
        for _ in range(100):
            if calls >= 2:
                break
            await asyncio.sleep(0.02)
        task.cancel()
    assert calls >= 2 and "skill curation failed" in caplog.text


# ---- Telegram ---------------------------------------------------------------------------------------


async def test_ac17_telegram_shows_stale_label_and_restores_from_the_archive(office, bot, clock):  # noqa: F811
    await bind(office, bot)
    await setup(office)
    await write(office, "stale-one")
    await write(office, "gone-one")
    clock.advance(20)
    await office.skills.pin(aref("stale-one"), False)
    await say(office, "/skills")
    labels = [b["text"] for m, p in bot.calls for row in ((p.get("reply_markup") or {}).get("inline_keyboard") or []) for b in row]
    assert any("stale-one" in t and "· cũ 20 ngày" in t for t in labels)
    clock.advance(15)
    await office.skills.curate()
    await say(office, "/skills")
    await press(office, bot, "Đã lưu trữ (2)")
    assert "2 skill đã lưu trữ" in last_text(bot)
    answer = await press(office, bot, "Khôi phục gone-one")
    assert "Đã khôi phục skill gone-one" in answer
    assert office.skills.exists(aref("gone-one"))


def test_the_archive_folder_is_not_a_valid_skill_name():
    from minions.services.skills import NAME

    assert not NAME.match(".archive")
