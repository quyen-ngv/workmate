"""AO-78: the run after a ticket is done proposes skills, memories and KB items as drafts that reach no prompt until a
person confirms them on one card; its cost is kept apart; the Số đo page tracks it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import OfficeError
from mimions.domain.knowledge import SkillRef, SkillScope
from mimions.domain.run import TurnResult, TurnStatus, Usage, WakeRequest, WakeSource
from mimions.domain.stage import StageRun, default_templates
from mimions.domain.work import InteractionKind, Ticket, TicketStatus
from mimions.engine import prompt_pack
from mimions.services import metrics
from mimions.services.learning import INPUT_LIMIT

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_web import HEADERS, login
from .test_web_team import office_client  # noqa: F401  (fixture re-export)

SKILL = {"name": "release-checklist", "description": "Trước khi gộp nhánh phát hành", "body": "1. Chạy test liên quan\n2. Ghi handoff"}
MEMORY = {"content": "Dự án cappybara: chạy ruff check, không chạy ruff format.", "kind": "lesson"}
KB = {"kind": "fact", "title": "Hàng đợi dự án tắt mặc định", "content": "one_at_a_time mặc định tắt từ AO-47."}


def answer(data: dict[str, Any], *, cost: float = 0.03, status: TurnStatus = TurnStatus.COMPLETED):
    async def script(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=status, structured=data, cost_usd=cost, usage=Usage(input_tokens=900, output_tokens=200))

    return script


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


async def ticket_in(office: Office, workflow: str, title: str = "Sửa thanh tab") -> Ticket:
    ticket = await office.tickets.create(title, description="Nhiều tab đẩy mất nút bên phải.")
    await office.db.execute("UPDATE tickets SET stage_template = ? WHERE id = ?", (workflow, ticket.id))
    return await office.tickets.get(ticket.id)


async def finish(office: Office, ticket: Ticket, to: TicketStatus = TicketStatus.DONE):
    """Close the ticket and hand the office the event it publishes."""
    before = await office.tickets.get(ticket.id)
    after = await office.tickets.force_status(ticket.id, to, by_name="Owner", reason="xong")
    return await office.learning.handle("ticket.updated", {"ticket": after.model_dump(), "previous": before.status.value})


async def learn_runs(office: Office, ticket: Ticket) -> list[dict[str, Any]]:
    return await office.db.fetchall("SELECT * FROM runs WHERE ticket_id = ? AND purpose = 'learn'", (ticket.id,))


async def ai_and_position(office: Office):
    ai = await office.ensure_ai()
    return ai, await office.org.get_position(ai.position_id)


def skills_in_prompt(office: Office, ai, position) -> list[str]:
    template = default_templates()["code"]
    stage = template.stage("build")
    pack = prompt_pack.build(
        actor=ai, ticket=Ticket(id=9, key="AO-90", title="t"), template=template, stage=stage,
        stage_run=StageRun(id=1, ticket_id=9, stage="build", attempt=1, started_at=""), language="Vietnamese", team_name=None,
        project_line="", dossier="", guidelines=[], memories=[], skills=office.skills.for_actor(ai, position),
        wake=WakeRequest(id=1, actor_id=ai.id, source=WakeSource.ASSIGNMENT), resumed=False, answered=[], new_comments=[],
        changes=[], office_runs_tests=True,
    )  # fmt: skip
    return pack.offered["skills"]


# ---- AC-1: one run, on the model of Cài đặt ------------------------------------------------------------------------


async def test_ac1_ticket_quick_xong_chay_dung_mot_run_nen_bang_haiku(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": []}))

    ready = asyncio.Event()
    task = asyncio.create_task(office.learning.run_forever(ready))
    await ready.wait()
    await office.tickets.force_status(ticket.id, TicketStatus.DONE, by_name="Owner", reason="xong")
    for _ in range(200):
        if [r for r in await learn_runs(office, ticket) if r["status"] != "running"]:
            break
        await asyncio.sleep(0.01)
    task.cancel()

    assert [s.model for s in runtime.specs] == ["haiku"]
    assert len(await learn_runs(office, ticket)) == 1


async def test_ac1_done_mo_lai_roi_done_lan_nua_van_chi_mot_run_nen(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts += [answer({"skills": [], "memories": [], "kb": []}), answer({"skills": [], "memories": [], "kb": []})]

    await finish(office, ticket)
    await office.tickets.force_status(ticket.id, TicketStatus.IN_PROGRESS, by_name="Owner", reason="mở lại")
    await finish(office, ticket)

    assert len(await learn_runs(office, ticket)) == 1


async def test_ac1_learn_model_sonnet_trong_cai_dat_thi_run_nen_dung_sonnet(office: Office, runtime: FakeRuntime) -> None:
    office.settings.learn_model = "sonnet"
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [], "memories": []}))

    await finish(office, ticket)

    assert runtime.specs[0].model == "sonnet"


async def test_ac1_ticket_bi_huy_khong_co_run_nen(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")

    await finish(office, ticket, TicketStatus.CANCELLED)

    assert await learn_runs(office, ticket) == []


# ---- AC-2: no tool ------------------------------------------------------------------------------------------------


async def test_ac2_run_nen_khong_co_tool_nao(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": []}))

    await finish(office, ticket)

    spec = runtime.specs[0]
    assert (spec.tools, spec.internal_tools, spec.mcp_servers) == ([], [], {})


# ---- AC-3: what the run reads -------------------------------------------------------------------------------------


async def test_ac3_dau_vao_co_dossier_tool_loi_check_fail_va_cau_hoi(office: Office) -> None:
    ticket = await ticket_in(office, "code")
    await office.tickets.put_document(ticket.id, "dossier", "## Bối cảnh\nOwner muốn giữ nút bên phải.", author="Mimions", base_revision=None)
    await add_run(office, "run-a", ticket, cost=0.2)
    await office.runs.event("run-a", "tool_use", {"id": "t1", "tool": "Bash", "input": {"command": "ruff format"}})
    await office.runs.event("run-a", "tool_result", {"id": "t1", "text": "định dạng lại 140 file", "error": True})
    await office.runs.event("run-a", "check", {"id": "repo:lint", "status": "failed", "summary": "E501 dòng quá dài"})
    question = await office.interactions.create(InteractionKind.QUESTION, {"question": "Giữ nút Files?"}, ticket_id=ticket.id)
    await office.interactions.resolve(question.id, {"answer": "Giữ"}, by="user")

    brief = await office.learning.brief(ticket)

    assert "Owner muốn giữ nút bên phải." in brief
    assert "- Bash: định dạng lại 140 file" in brief
    assert "- repo:lint: E501 dòng quá dài" in brief
    assert "- Giữ nút Files? → Giữ" in brief


@pytest.mark.parametrize(("size", "expected"), [(INPUT_LIMIT, INPUT_LIMIT), (INPUT_LIMIT + 1, INPUT_LIMIT)])
async def test_ac3_dau_vao_dai_qua_40000_ky_tu_bi_cat(office: Office, size: int, expected: int) -> None:
    ticket = await ticket_in(office, "code")
    head = len(await office.learning.brief(ticket)) - len("(none)")
    await office.tickets.put_document(ticket.id, "dossier", "x" * (size - head), author="Mimions", base_revision=None)

    brief = await office.learning.brief(ticket)

    assert len(brief) == expected


# ---- AC-4, AC-5: what each workflow may propose -------------------------------------------------------------------


async def test_ac4_luong_code_tao_mot_skill_nhap_va_mot_memory_nhap(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": [MEMORY]}))

    card = await finish(office, ticket)

    assert [(i["type"], i["title"]) for i in card.payload["items"]] == [("skill", "release-checklist"), ("memory", "lesson")]


async def test_ac4_luong_code_bo_phan_kb_cua_ket_qua(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": [MEMORY], "kb": [KB]}))

    card = await finish(office, ticket)

    assert [i["type"] for i in card.payload["items"]] == ["skill", "memory"]
    assert await office.knowledge.list(ticket_id=ticket.id) == []


async def test_ac5_luong_quick_tao_kb_trang_thai_proposed_gan_ticket(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": [KB]}))

    await finish(office, ticket)

    items = await office.knowledge.list(ticket_id=ticket.id)
    assert [(i.title, i.status) for i in items] == [("Hàng đợi dự án tắt mặc định", "proposed")]


async def test_ac5_luong_quick_tao_ca_ba_loai_nhap(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": [MEMORY], "kb": [KB]}))

    card = await finish(office, ticket)

    assert [i["type"] for i in card.payload["items"]] == ["skill", "memory", "kb"]


async def test_ac5_kb_proposed_khong_vao_tim_kiem_cua_prompt(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": [KB]}))

    await finish(office, ticket)

    assert await office.knowledge.search("Hàng đợi dự án mặc định", team_id=ticket.team_id) == []


# ---- AC-6, AC-7: drafts are in no prompt --------------------------------------------------------------------------


async def test_ac6_skill_nhap_khong_co_trong_danh_sach_skills(office: Office, runtime: FakeRuntime) -> None:
    ai, position = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": []}))

    await finish(office, ticket)

    assert "release-checklist" not in skills_in_prompt(office, ai, position)


async def test_ac6_skill_nhap_bi_bo_thi_thu_muc_nhap_bi_xoa(office: Office, runtime: FakeRuntime) -> None:
    ai, position = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": []}))
    card = await finish(office, ticket)

    await office.answer(card.id, {"approved": True, "items": [{"n": 1, "keep": False}]}, by="user")

    drafts = office.settings.data_dir / "skills" / ".drafts" / "actors" / ai.name / "release-checklist"
    assert (drafts.exists(), "release-checklist" in skills_in_prompt(office, ai, position)) == (False, False)


async def test_ac7_memory_nhap_khong_co_trong_context_va_tim_kiem(office: Office, runtime: FakeRuntime) -> None:
    ai, _ = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [], "memories": [MEMORY]}))

    await finish(office, ticket)

    found = await office.memory.context_for(ai, "ruff format cappybara") + await office.memory.search(ai, "ruff format cappybara")
    assert found == []


async def test_ac7_memory_nhap_duoc_xac_nhan_thi_co_trong_context(office: Office, runtime: FakeRuntime) -> None:
    ai, _ = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [], "memories": [MEMORY]}))
    card = await finish(office, ticket)

    await office.answer(card.id, {"approved": True}, by="user")

    assert [m.content for m in await office.memory.context_for(ai, "ruff format cappybara")] == [MEMORY["content"]]


# ---- AO-102: a card of more than 5 items keeps every choice --------------------------------------------------------

SEVEN_ITEMS = {
    "skills": [SKILL, {**SKILL, "name": "merge-main-local"}],
    "memories": [
        {"content": "Dự án cappybara: chạy python bằng py.", "kind": "fact"},
        {"content": "Dự án cappybara: chưa có UI profile nên không chụp được màn hình.", "kind": "fact"},
        {"content": "Token Claude hết hạn thì chờ đăng nhập, không quay về ~/.claude.", "kind": "decision"},
        {"content": "Trả lời mọi finding của review trước khi báo xong ticket.", "kind": "lesson"},
        {"content": "Khi hook báo office sắp restart, dừng lượt ngay.", "kind": "lesson"},
    ],
}
DROP_FIRST_AND_SEVENTH = {
    "approved": True,
    "items": [{"n": 1, "keep": False}, *({"n": n, "keep": True} for n in range(2, 7)), {"n": 7, "keep": False}],
}


async def test_ao102_the_bay_muc_bo_muc_1_va_7_thi_kept_la_2_den_6(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer(SEVEN_ITEMS))
    card = await finish(office, ticket)

    resolved = await office.answer(card.id, DROP_FIRST_AND_SEVENTH, by="user")

    assert resolved.response["kept"] == [2, 3, 4, 5, 6]


async def test_ao102_the_bay_muc_bo_muc_7_thi_memory_cua_muc_7_bi_xoa(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer(SEVEN_ITEMS))
    card = await finish(office, ticket)
    seventh = card.payload["items"][6]

    await office.answer(card.id, DROP_FIRST_AND_SEVENTH, by="user")

    row = await office.db.fetchone("SELECT deleted_at FROM memories WHERE id = ?", (seventh["ref"],))
    assert (seventh["type"], row["deleted_at"] is not None) == ("memory", True)


# ---- AC-8: one card -----------------------------------------------------------------------------------------------


async def test_ac8_khong_de_xuat_muc_nao_thi_khong_tao_the(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": []}))

    card = await finish(office, ticket)

    assert (card, await office.interactions.pending(ticket_id=ticket.id)) == (None, [])


async def test_ac8_the_cho_lam_ticket_done_hien_can_toi(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": [], "kb": []}))

    await finish(office, ticket)

    status = await office.stages.status(ticket.id, viewer="user")
    assert (status["status"], status["needs_viewer"]) == ("done", True)


# ---- AC-9: a confirmed skill is in the prompts that follow --------------------------------------------------------


async def test_ac9_xac_nhan_skill_nhap_thi_for_actor_co_skill(office: Office, runtime: FakeRuntime) -> None:
    ai, position = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": []}))
    card = await finish(office, ticket)

    await office.answer(card.id, {"approved": True, "items": [{"n": 1, "keep": True}]}, by="user")

    assert [s.ref.name for s in office.skills.for_actor(ai, position)] == ["release-checklist"]


async def test_ac9_xac_nhan_skill_nhap_thi_prompt_run_sau_co_skill(office: Office, runtime: FakeRuntime) -> None:
    ai, position = await ai_and_position(office)
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": []}))
    card = await finish(office, ticket)

    await office.answer(card.id, {"approved": True}, by="user")

    assert skills_in_prompt(office, ai, position) == ["release-checklist"]


async def test_ac9_xac_nhan_skill_trung_ten_tra_loi_422_va_giu_skill_cu(office: Office, runtime: FakeRuntime) -> None:
    ai, _ = await ai_and_position(office)
    ref = SkillRef(scope=SkillScope.ACTOR, owner=ai.name, name="release-checklist")
    await office.skills.save(ref, "Bản cũ", "Bước cũ", author="user")
    ticket = await ticket_in(office, "code")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": []}))
    card = await finish(office, ticket)

    with pytest.raises(OfficeError, match="đã có skill 'release-checklist'") as raised:
        await office.answer(card.id, {"approved": True}, by="user")

    assert (raised.value.code, office.skills.get(ref).description) == (422, "Bản cũ")


# ---- AC-10: its cost apart ----------------------------------------------------------------------------------------


async def test_ac10_work_summary_ghi_rieng_chi_phi_run_nen(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    await add_run(office, "run-b", ticket, cost=0.5)
    runtime.scripts.append(answer({"skills": [], "memories": [], "kb": []}, cost=0.04))

    await finish(office, ticket)

    summary = await office.runs.work_summary(ticket.id)
    assert (summary["learn_cost_usd"], round(summary["cost_usd"], 2)) == (0.04, 0.54)


async def test_ac10_run_nen_loi_ghi_failed_kem_chi_phi_ticket_van_done(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    runtime.scripts.append(answer({}, cost=0.01, status=TurnStatus.ERROR))

    card = await finish(office, ticket)

    run = (await learn_runs(office, ticket))[0]
    assert (card, run["status"], run["cost_usd"], (await office.tickets.get(ticket.id)).status) == (None, "failed", 0.01, TicketStatus.DONE)


# ---- AC-15: the numbers of Số đo ----------------------------------------------------------------------------------


async def add_run(office: Office, run_id: str, ticket: Ticket, *, cost: float, stats: dict[str, Any] | None = None, stage: str = "", purpose: str | None = None) -> None:
    stage_run_id = None
    if stage:
        cur = await office.db.execute(
            "INSERT INTO stage_runs(ticket_id, stage, attempt, started_at) VALUES (?, ?, 1, datetime('now'))", (ticket.id, stage)
        )
        stage_run_id = cur.lastrowid
    ai = await office.ensure_ai()
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at, cost_usd, stats_json, stage_run_id, purpose) "
        "VALUES (?, ?, 'ticket', ?, 'succeeded', strftime('%Y-%m-%dT%H:%M:%S', 'now'), strftime('%Y-%m-%dT%H:%M:%S', 'now'), ?, ?, ?, ?)",
        (run_id, ai.id, ticket.id, cost, json.dumps(stats or {}), stage_run_id, purpose),
    )


async def test_ac15_tracking_tinh_dung_cac_chi_so(office: Office, runtime: FakeRuntime) -> None:
    ticket = await ticket_in(office, "quick")
    context = {"memories": 2, "kb": 1, "skills": 3, "similar": 2, "skills_used": 1, "similar_used": 1}
    await add_run(office, "run-u1", ticket, cost=0.30, stats={"tool_calls": 10, "context": context}, stage="understand")
    await add_run(office, "run-u2", ticket, cost=0.40, stats={"tool_calls": 12, "context": context}, stage="understand")
    runtime.scripts.append(answer({"skills": [SKILL], "memories": [MEMORY], "kb": [KB]}, cost=0.05))
    await finish(office, ticket)

    tracked = await metrics.tracking(office.db, days=7)

    assert tracked == {
        "understand_runs": 2, "understand_cost_usd": 0.35, "understand_tool_calls": 11.0, "done": 1,
        "drafts": {"skill": 1, "memory": 1, "kb": 1}, "drafts_per_3_done": 6.0, "learn_runs": 1, "learn_cost_usd": 0.05,
        "context": {"memories": 4, "kb": 2, "skills": 6, "similar": 4, "skills_used": 2, "similar_used": 2},
    }  # fmt: skip


async def test_ac15_khong_co_run_trong_khoang_ngay_thi_chi_so_la_none(office: Office) -> None:
    tracked = await metrics.tracking(office.db, days=7)

    assert (tracked["understand_cost_usd"], tracked["understand_tool_calls"], tracked["drafts_per_3_done"], tracked["learn_cost_usd"]) == (None, None, None, None)


def test_ac15_api_metrics_tra_muc_tracking(office_client) -> None:
    _office, client = office_client
    login(client)

    body = client.get("/api/metrics?days=7", headers=HEADERS).json()

    assert body["tracking"]["learn_runs"] == 0


def test_ac1_cai_dat_doi_model_run_nen(office_client) -> None:
    office, client = office_client
    login(client)

    reply = client.post("/api/setup/learn", json={"model": "sonnet"}, headers=HEADERS)

    assert (reply.status_code, office.settings.learn_model) == (200, "sonnet")
