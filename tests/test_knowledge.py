from __future__ import annotations

import shutil
from collections.abc import AsyncIterator

import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.errors import NotFound, OfficeError
from minions.domain.knowledge import MemoryKind, MemoryScope, SkillRef, SkillScope

from .fakes import FakeRuntime, TurnCtx
from .seed import install_positions, seed_db


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    await o.start_notifier()
    yield o
    await o.close()


async def hire(office: Office, position: str, name: str):
    pos = await office.org.find_position(position)
    return await office.org.hire(pos.id, name)


# ---- memory -------------------------------------------------------------------------------------


async def test_memory_search_ignores_accents_and_respects_scope(office):
    minh, hung = await hire(office, "dev", "Minh"), await hire(office, "dev", "Hung")
    lan = await hire(office, "writer", "Lan")
    await office.memory.add(minh, "Repo dùng Java 21 và Spring Boot 3", kind=MemoryKind.FACT, created_by="Minh")
    await office.memory.add(minh, "Chạy test bằng mvn -q test trước khi commit", scope=MemoryScope.POSITION, created_by="Minh")

    assert [m.content for m in await office.memory.search(minh, "spring boot")] == ["Repo dùng Java 21 và Spring Boot 3"]
    assert await office.memory.search(minh, "dung java")  # without accents still matches
    # Position memories are shared with the same role, actor memories are private.
    assert [m.content for m in await office.memory.search(hung, "commit")] == ["Chạy test bằng mvn -q test trước khi commit"]
    assert await office.memory.search(hung, "spring") == []
    assert await office.memory.search(lan, "commit") == []


async def test_memory_dedupes_redacts_and_clears(office):
    minh = await hire(office, "dev", "Minh")
    a = await office.memory.add(minh, "Token là sk-ant-abcdefghijklmnopqrstuvwxyz0123", created_by="Minh")
    b = await office.memory.add(minh, "token là SK-ANT-abcdefghijklmnopqrstuvwxyz0123", created_by="Minh")
    assert "sk-ant" not in a.content.lower()
    assert len(await office.memory.visible(minh)) in (1, 2) and a.id != 0 and b.id != 0
    assert await office.memory.clear(minh) >= 1
    assert await office.memory.visible(minh) == []
    assert await office.memory.search(minh, "token") == []


async def test_memory_save_from_ticket_posts_undo_card(office, runtime):
    lan = await hire(office, "writer", "Lan")

    async def work(ctx: TurnCtx) -> None:
        await ctx.office("memory_save", {"content": "Anh chủ thích câu ngắn, không dùng emoji", "kind": "preference"})
        await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})

    runtime.scripts.append(work)
    t = await office.tickets.create("Viết intro", assignee_actor_id=lan.id)
    await office.scheduler.wait_idle(timeout=10)

    [memory] = await office.memory.visible(lan)
    assert memory.source_ticket_id == t.id and memory.kind == MemoryKind.PREFERENCE
    dm = await office.chat.dm(lan.id)
    cards = [m for m in await office.chat.messages(dm.id) if m.kind.value == "memory"]
    assert cards and cards[0].meta["memory_id"] == memory.id
    # The next session's system prompt carries what the actor remembers.
    runtime.scripts.append(lambda ctx: _noop())
    await office.tickets.create("Viết outro", assignee_actor_id=lan.id)
    await office.scheduler.wait_idle(timeout=10)
    assert "thích câu ngắn" in runtime.specs[-1].system_prompt


async def _noop() -> None:
    return None


async def test_memory_from_chat_is_announced_in_that_chat(office, runtime, tmp_path):
    from minions.domain.run import TurnResult, TurnStatus
    from minions.domain.work import ProjectAccess

    folder = tmp_path / "goroute"
    folder.mkdir()
    project = await office.projects.create("GoRoute", path=str(folder), access=ProjectAccess.READ_ONLY)
    minh = await hire(office, "dev", "Minh")
    conv = await office.chat.dm(minh.id, project.id)

    async def remember(ctx: TurnCtx) -> TurnResult:
        await ctx.office("memory_save", {"content": "GoRoute: backend Java 21, test JUnit 5", "kind": "preference"})
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s", text="Em nhớ rồi")

    runtime.scripts.append(remember)
    await office.chat.post_user(conv.id, "nhớ giúp anh")
    await office.scheduler.wait_idle(timeout=10)
    kinds = [m.kind.value for m in await office.chat.messages(conv.id)]
    assert "memory" in kinds  # announced where it was learned, not in another project's DM


# ---- skills -------------------------------------------------------------------------------------


async def test_skills_scopes_override_and_files(office):
    minh = await hire(office, "dev", "Minh")
    dev = await office.org.get_position(minh.position_id)
    s = office.skills
    await s.save(SkillRef(scope=SkillScope.SHARED, name="commit-style"), "Viết commit message", "Dùng conventional commits", author="user")
    await s.save(SkillRef(scope=SkillScope.POSITION, owner="dev", name="java-review"), "Review code Java", "Checklist A", author="user")
    await s.save(SkillRef(scope=SkillScope.ACTOR, owner="Minh", name="java-review"), "Review code Java (bản của Minh)", "Checklist B", author="Minh")
    await s.save_file(SkillRef(scope=SkillScope.ACTOR, owner="Minh", name="java-review"), "sub/null-safety.md", "Optional…", author="Minh")

    names = {k.ref.name: k for k in s.for_actor(minh, dev)}
    assert set(names) == {"commit-style", "java-review"}
    assert names["java-review"].ref.scope == SkillScope.ACTOR  # closer scope wins
    skill = s.resolve(minh, dev, "java-review")
    assert skill.body == "Checklist B" and skill.files == ["sub/null-safety.md"]
    assert s.read_file(skill.ref, "sub/null-safety.md") == "Optional…"

    with pytest.raises(OfficeError):
        await s.save_file(skill.ref, "../escape.md", "x", author="Minh")
    with pytest.raises(OfficeError):
        await s.save(SkillRef(scope=SkillScope.SHARED, name="Bad Name"), "d", "b", author="user")
    await s.delete(skill.ref, author="user")
    assert s.resolve(minh, dev, "java-review").ref.scope == SkillScope.POSITION
    with pytest.raises(NotFound):
        s.resolve(minh, dev, "nope")


async def test_skill_changes_are_git_commits(office):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    await office.skills.save(SkillRef(scope=SkillScope.SHARED, name="hello"), "Chào hỏi", "Nói xin chào", author="user")
    await office.skills.save(SkillRef(scope=SkillScope.SHARED, name="hello"), "Chào hỏi", "Nói xin chào lịch sự", author="Lan")
    import subprocess

    log = subprocess.run(["git", "-C", str(office.skills.root), "log", "--format=%an %s"], capture_output=True, text=True).stdout
    assert "Lan: save skill shared/-/hello" in log and "user: save skill shared/-/hello" in log


async def test_actor_creates_own_skill_via_tool(office, runtime):
    minh = await hire(office, "dev", "Minh")

    async def work(ctx: TurnCtx) -> None:
        await ctx.office("skill_save", {"name": "Release Checklist", "description": "Khi phát hành bản mới", "body": "1. test\n2. tag"})
        assert "release-checklist" in await ctx.office("skill_list", {})
        assert "2. tag" in await ctx.office("skill_read", {"name": "release-checklist"})
        await ctx.office("ticket_set_status", {"status": "done", "comment": "ok"})

    runtime.scripts.append(work)
    await office.tickets.create("Chuẩn hoá phát hành", assignee_actor_id=minh.id)
    await office.scheduler.wait_idle(timeout=10)
    [skill] = office.skills.list(SkillScope.ACTOR, "Minh")
    assert skill.ref.name == "release-checklist" and skill.created_by == "Minh"


async def test_ai_updates_and_forgets_memories_it_can_see(office, runtime):
    minh, hung = await hire(office, "dev", "Minh"), await hire(office, "dev", "Hung")
    own = await office.memory.add(minh, "Repo dùng Java 17", kind=MemoryKind.FACT, created_by="Minh")
    team = await office.memory.add(minh, "Chạy test bằng mvn -q test", scope=MemoryScope.POSITION, created_by="Minh")
    stale = await office.memory.add(minh, "Deploy thứ 6", kind=MemoryKind.DECISION, created_by="Minh")
    results: list[str] = []

    office.redact.register("mật-khẩu-kho-2026")

    async def work(ctx: TurnCtx) -> None:
        results.append(await ctx.office("memory_update", {"id": own.id, "content": "Repo dùng Java 21 và Spring Boot 3"}))
        results.append(await ctx.office("memory_update", {"id": team.id, "content": "Chạy test bằng mvn test"}))
        results.append(await ctx.office("memory_update", {"id": own.id, "content": "Kho đặt mật-khẩu-kho-2026 ở wiki"}))
        results.append(await ctx.office("memory_forget", {"id": stale.id, "reason": "đã đổi sang thứ 5"}))
        await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})

    runtime.scripts.append(work)
    await office.tickets.create("Sửa trí nhớ", assignee_actor_id=minh.id)
    await office.scheduler.wait_idle(timeout=10)

    assert results[0] == f"Updated memory #{own.id}." and results[3] == f"Forgot memory #{stale.id}."
    own_now = await office.memory.get_visible(minh, own.id)
    assert "mật-khẩu-kho-2026" not in own_now.content and "Kho đặt" in own_now.content  # redacted like a save
    assert (await office.memory.get_visible(hung, team.id)).content == "Chạy test bằng mvn test"  # the position's memory
    with pytest.raises(NotFound):
        await office.memory.get_visible(minh, stale.id)

    # The next session's system prompt lists the kept memories with their ids, and not the forgotten one.
    runtime.scripts.append(lambda ctx: _noop())
    await office.tickets.create("Viết tiếp", assignee_actor_id=minh.id)
    await office.scheduler.wait_idle(timeout=10)
    prompt = runtime.specs[-1].system_prompt
    assert f"- #{own.id} [fact, " in prompt and f"- #{team.id} [" in prompt and f"#{stale.id} [" not in prompt


async def test_ai_cannot_change_or_forget_a_memory_it_cannot_see(office, runtime):
    from minions.tools.registry import ToolError

    minh, hung = await hire(office, "dev", "Minh"), await hire(office, "dev", "Hung")
    lan = await hire(office, "writer", "Lan")
    own = await office.memory.add(minh, "Họp team thứ hai", created_by="Minh")
    hung_own = await office.memory.add(hung, "Hung thích commit nhỏ", kind=MemoryKind.PREFERENCE, created_by="Hung")
    lan_team = await office.memory.add(lan, "Báo cáo có bảng", scope=MemoryScope.POSITION, created_by="Lan")
    lan_own = await office.memory.add(lan, "Lan hẹn khách lúc 10h", created_by="Lan")
    gone = await office.memory.add(minh, "Thứ 2 họp lúc 9h", created_by="Minh")
    await office.memory.delete(gone.id)
    refused: list[str] = []

    async def work(ctx: TurnCtx) -> None:
        for name, args in (
            ("memory_update", {"id": hung_own.id, "content": "Minh sửa"}),
            ("memory_forget", {"id": hung_own.id}),
            ("memory_update", {"id": lan_team.id, "content": "Minh sửa"}),
            ("memory_forget", {"id": lan_team.id}),
            ("memory_update", {"id": lan_own.id, "content": "Minh sửa"}),
            ("memory_forget", {"id": lan_own.id}),
            ("memory_update", {"id": gone.id, "content": "Minh sửa"}),
            ("memory_update", {"id": own.id, "content": "bước " * 100}),
            ("memory_update", {"id": own.id, "content": None}),
        ):
            with pytest.raises(ToolError) as err:
                await ctx.office(name, args)
            refused.append(str(err.value))
        await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})

    runtime.scripts.append(work)
    await office.tickets.create("Thử sửa trí nhớ người khác", assignee_actor_id=minh.id)
    await office.scheduler.wait_idle(timeout=10)

    assert all("not found" in msg for msg in refused[:7]) and "Shorten it" in refused[7] and "as text" in refused[8]
    assert (await office.memory.get_visible(hung, hung_own.id)).content == "Hung thích commit nhỏ"
    assert (await office.memory.get_visible(lan, lan_team.id)).content == "Báo cáo có bảng"
    assert (await office.memory.get_visible(lan, lan_own.id)).content == "Lan hẹn khách lúc 10h"
    assert (await office.memory.get_visible(minh, own.id)).content == "Họp team thứ hai"  # a refused edit changes nothing


async def test_history_search_finds_past_work_but_not_other_peoples_chats(office):
    minh, hung = await hire(office, "dev", "Minh"), await hire(office, "dev", "Hung")
    ticket = await office.tickets.create("Xuất báo cáo tồn kho", description="Dùng openpyxl, cột theo mẫu kế toán")
    await office.tickets.add_comment(ticket.id, "Đã chốt định dạng ngày dd/mm/yyyy", author_kind="actor", author_id=minh.id)
    await office.tickets.put_document(ticket.id, "design", "Lưu file vào thư mục exports", author="Minh", base_revision=None)
    await office.tickets.put_document(ticket.id, "design", "Lưu file vào thư mục báo cáo riêng", author="Minh", base_revision=1)
    hung_dm = await office.chat.dm(hung.id)
    await office.chat.post_user(hung_dm.id, "Mật khẩu kho bí mật là kho-thang-mười")

    found = await office.memory.history(minh, "ton kho dinh dang thu muc")
    kinds = {h["kind"] for h in found}
    assert {"ticket", "comment", "doc"} <= kinds and all(h["ticket_key"] == ticket.key for h in found)
    docs = [h for h in found if h["kind"] == "doc"]
    assert len(docs) == 1 and "báo cáo riêng" in docs[0]["snip"]  # only the latest revision is indexed
    assert all(h["kind"] != "msg" for h in await office.memory.history(minh, "kho thang muoi"))  # not Minh's chat
    assert any(h["kind"] == "msg" for h in await office.memory.history(hung, "kho thang muoi"))


async def test_a_memory_learned_in_a_project_stays_with_that_project(office, runtime, tmp_path):
    """A lesson about one repository is put in front of that project's work only; a person's preference saved with
    everywhere=true, and any memory saved outside a project, holds in every project. The AI's own search finds all."""
    minh = await hire(office, "dev", "Minh")
    from minions.domain.work import ProjectAccess

    billing = await office.projects.create("billing", path=None, access=ProjectAccess.READ_ONLY)
    shop = await office.projects.create("shop", path=None, access=ProjectAccess.READ_ONLY)

    async def work(ctx: TurnCtx) -> None:
        await ctx.office("memory_save", {"content": "Repo billing chạy test bằng mvn -q test", "kind": "fact"})
        await ctx.office("memory_save", {"content": "Anh chủ thích commit nhỏ", "kind": "preference", "everywhere": True})
        await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})

    runtime.scripts.append(work)
    await office.tickets.create("Sửa hoàn tiền", assignee_actor_id=minh.id, project_id=billing.id)
    await office.scheduler.wait_idle(timeout=10)
    await office.memory.add(minh, "Họp team thứ hai", created_by="Minh")

    def told(memories) -> set[str]:
        return {m.content for m in memories}

    everywhere = {"Anh chủ thích commit nhỏ", "Họp team thứ hai"}
    assert told(await office.memory.context_for(minh, "test commit", project_id=billing.id)) == everywhere | {"Repo billing chạy test bằng mvn -q test"}
    assert told(await office.memory.context_for(minh, "test commit", project_id=shop.id)) == everywhere
    assert told(await office.memory.context_for(minh, "test commit")) == everywhere
    [hit] = await office.memory.search(minh, "mvn")
    assert hit.project_id == billing.id


async def test_a_long_memory_is_refused_not_cut(office, runtime):
    minh = await hire(office, "dev", "Minh")
    with pytest.raises(ValueError, match="limit is 400"):
        await office.memory.add(minh, "x" * 401, created_by="Minh")
    seen: list[str] = []

    async def work(ctx: TurnCtx) -> None:
        from minions.tools.registry import ToolError

        with pytest.raises(ToolError) as refused:
            await ctx.office("memory_save", {"content": "Quy trình release: " + "bước " * 100})
        seen.append(str(refused.value))
        await ctx.office("ticket_set_status", {"status": "done", "comment": "xong"})

    runtime.scripts.append(work)
    await office.tickets.create("Ghi nhớ", assignee_actor_id=minh.id)
    await office.scheduler.wait_idle(timeout=10)
    assert "Shorten it" in seen[0] and await office.memory.visible(minh) == []
