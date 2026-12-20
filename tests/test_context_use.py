"""AO-78: the project's convention files are in the stage system prompt (capped at 32 KiB, after every office rule), and a
run records what the team knows that its prompt was given and which of it the AI used."""

from __future__ import annotations

from pathlib import Path

import pytest

from mimions.core.stats import RunStats
from mimions.domain.knowledge import Memory, MemoryKind, MemoryScope, Skill, SkillRef, SkillScope
from mimions.domain.org import Actor
from mimions.domain.run import WakeRequest, WakeSource
from mimions.domain.stage import StageRun, default_templates
from mimions.domain.work import Project, Ticket
from mimions.engine import context, prompt_pack
from mimions.services.knowledge import KbItem

READ_THEM = "read them before you change anything"
CUT = "phần còn lại đọc ở"


def project_with(tmp_path: Path, files: dict[str, str]) -> Project:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8", newline="")
    return Project(id="p1", name="cappybara", path=str(tmp_path))


def stage_prompt(*, conventions: str = "", project_line: str = "", **known) -> prompt_pack.StagePrompt:
    template = default_templates()["code"]
    stage = template.stage("understand")
    return prompt_pack.build(
        actor=Actor(id="copilot", position_id="ai-engineer", name="Mimions"), ticket=Ticket(id=1, key="AO-78", title="Memory"),
        template=template, stage=stage, stage_run=StageRun(id=1, ticket_id=1, stage="understand", attempt=1, started_at=""),
        language="Vietnamese", team_name=None, project_line=project_line, dossier="", guidelines=[],
        memories=known.get("memories", []), skills=known.get("skills", []), similar=known.get("similar"), kb=known.get("kb"),
        wake=WakeRequest(id=1, actor_id="copilot", source=WakeSource.ASSIGNMENT), resumed=False, answered=[], new_comments=[],
        changes=[], office_runs_tests=True, conventions=conventions,
    )  # fmt: skip


def memory(memory_id: int) -> Memory:
    return Memory(id=memory_id, scope=MemoryScope.ACTOR, kind=MemoryKind.LESSON, content=f"Bài học số {memory_id}", created_by="Mimions")


def skill(name: str) -> Skill:
    return Skill(ref=SkillRef(scope=SkillScope.SHARED, name=name), description=f"Dùng khi {name}")


def kb_item(item_id: int) -> KbItem:
    return KbItem(id=item_id, kind="fact", title="Hàng đợi tắt mặc định", content="AO-47", created_by="Mimions")


def similar(key: str) -> dict[str, str]:
    return {"key": key, "title": "Nghiên cứu memory", "status": "done"}


# ---- AC-11, AC-12: convention files --------------------------------------------------------------------------------


def test_ac11_agents_md_2kib_nam_trong_system_prompt_va_bo_cau_dan_doc(tmp_path: Path) -> None:
    project = project_with(tmp_path, {"AGENTS.md": "Dùng ruff check.\n" + "x" * 2000})
    block = context.convention_block(project)

    pack = stage_prompt(conventions=block, project_line=context.project_line(project, str(tmp_path), conventions=block))

    assert ("Dùng ruff check." in pack.system, READ_THEM in pack.system + pack.turn) == (True, False)


def test_ac11_khong_co_file_quy_uoc_thi_khong_co_phan_conventions(tmp_path: Path) -> None:
    project = project_with(tmp_path, {})

    block = context.convention_block(project)

    assert (block, context.project_line(project, str(tmp_path), conventions=block)) == ("", context.project_line(project, str(tmp_path)))


def test_ac11_quy_uoc_dat_sau_moi_quy_tac_office(tmp_path: Path) -> None:
    block = context.convention_block(project_with(tmp_path, {"CLAUDE.md": "Quy ước riêng của dự án"}))

    pack = stage_prompt(conventions=block)

    assert pack.system.endswith("## CLAUDE.md\nQuy ước riêng của dự án")
    assert pack.system.index(pack.parts["stage"]) < pack.system.index("# Project conventions")


def test_ac11_tong_dung_32768_byte_nap_du_khong_cat(tmp_path: Path) -> None:
    project = project_with(tmp_path, {"AGENTS.md": "a" * 32_768})

    block = context.convention_block(project)

    assert (block.endswith("a" * 32_768), CUT in block) == (True, False)


def test_ac12_tong_32769_byte_cat_o_32768_va_ghi_file_bi_cat(tmp_path: Path) -> None:
    project = project_with(tmp_path, {"AGENTS.md": "a" * 32_769})

    block = context.convention_block(project)

    assert block.endswith("\n" + "a" * 32_768 + "\nphần còn lại đọc ở AGENTS.md")


def test_ac12_agents_20kib_claude_20kib_thi_claude_bi_cat(tmp_path: Path) -> None:
    project = project_with(tmp_path, {"AGENTS.md": "a" * 20_480, "CLAUDE.md": "c" * 20_480})

    block = context.convention_block(project)

    assert ("## AGENTS.md\n" + "a" * 20_480 + "\n\n" in block, block.endswith("\n" + "c" * 12_288 + "\nphần còn lại đọc ở CLAUDE.md")) == (True, True)


# ---- AC-13, AC-14: what the prompt was given and what was used -----------------------------------------------------


def test_ac13_run_ghi_so_memory_kb_skill_ticket_tuong_tu_da_dua_vao() -> None:
    pack = stage_prompt(
        memories=[memory(1), memory(2)], kb=[kb_item(7)], skills=[skill("release-checklist"), skill("data-analysis"), skill("doc-standards")],
        similar=[similar("AO-71"), similar("AO-47")],
    )  # fmt: skip
    stats = RunStats(offered=pack.offered)

    assert stats.summary()["context"] == {"memories": 2, "kb": 1, "skills": 3, "similar": 2, "skills_used": 0, "similar_used": 0}


def test_ac13_khong_dua_gi_vao_thi_cac_so_deu_0() -> None:
    stats = RunStats(offered=stage_prompt().offered)

    assert stats.summary()["context"] == {"memories": 0, "kb": 0, "skills": 0, "similar": 0, "skills_used": 0, "similar_used": 0}


def test_ac13_run_khong_phai_stage_khong_co_muc_context() -> None:
    assert "context" not in RunStats().summary()


def test_ac14_skill_read_hai_lan_mot_skill_trong_prompt_dem_mot() -> None:
    stats = RunStats(offered={"skills": ["release-checklist"], "similar": []})

    stats.record("mcp__office__skill_read", {"name": "release-checklist"})
    stats.record("mcp__office__skill_read", {"name": "release-checklist"})

    assert stats.summary()["context"]["skills_used"] == 1


def test_ac14_skill_read_skill_khong_co_trong_prompt_khong_dem() -> None:
    stats = RunStats(offered={"skills": ["release-checklist"], "similar": []})

    stats.record("mcp__office__skill_read", {"name": "data-analysis"})

    assert stats.summary()["context"]["skills_used"] == 0


@pytest.mark.parametrize("tool", ["mcp__office__doc_get", "mcp__office__ticket_get"])
def test_ac14_doc_get_hoac_ticket_get_ticket_tuong_tu_duoc_dem(tool: str) -> None:
    stats = RunStats(offered={"skills": [], "similar": ["AO-71"]})

    stats.record(tool, {"ticket": "AO-71", "key": "dossier"})

    assert stats.summary()["context"]["similar_used"] == 1


def test_ac14_doc_get_roi_ticket_get_cung_ticket_dem_mot_lan() -> None:
    stats = RunStats(offered={"skills": [], "similar": ["AO-71"]})

    stats.record("mcp__office__doc_get", {"ticket": "AO-71", "key": "dossier"})
    stats.record("mcp__office__ticket_get", {"ticket": "AO-71"})

    assert stats.summary()["context"]["similar_used"] == 1


def test_ac14_doc_get_ticket_khong_co_trong_prompt_khong_dem() -> None:
    stats = RunStats(offered={"skills": [], "similar": ["AO-71"]})

    stats.record("mcp__office__doc_get", {"ticket": "AO-12", "key": "dossier"})

    assert stats.summary()["context"]["similar_used"] == 0
