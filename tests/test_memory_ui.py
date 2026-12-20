"""AO-105: people see the memories in use on the Kiến thức page and drop a wrong one ("Bỏ"): the API on a real office,
the page in a real browser with the office's API faked by the test (tests/test_answered_cards.py)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from playwright.async_api import Route, expect

from minions.app import Office
from minions.config import Settings
from minions.domain.knowledge import MemoryKind, MemoryScope
from minions.web.server import create_app

from .fakes import FakeRuntime
from .seed import install_positions, seed_db
from .test_answered_cards import BASE, FakeOffice, browser, open_page  # noqa: F401  (fixture re-export)

TOKEN = "t" * 40
HEADERS = {"X-Requested-With": "minions"}


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    await o.close()


@pytest.fixture
async def client(office) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(office, TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765", headers=HEADERS) as c:
        await c.get(f"/login?t={TOKEN}")
        yield c


async def test_ac1_danh_sach_chi_co_memory_dang_dung(office, client):
    ai = await office.ensure_ai()
    ticket = await office.tickets.create("Báo office sắp restart", description="hook restart")
    kept = await office.memory.add(ai, "Dự án cappybara: chạy python bằng py", kind=MemoryKind.FACT, scope=MemoryScope.SHARED, created_by="Lan", source_ticket_id=ticket.id)
    lesson = await office.memory.add(ai, "Hook báo restart thì dừng lượt ngay", created_by="Minions")
    await office.memory.add(ai, "Nháp chưa ai xác nhận", created_by="Minions", draft=True)
    gone = await office.memory.add(ai, "Deploy vào thứ 6", kind=MemoryKind.DECISION, created_by="Minions")
    await office.memory.delete(gone.id)

    response = await client.get("/api/memories")

    assert response.status_code == 200
    rows = {m["id"]: m for m in response.json()}
    assert sorted(rows) == sorted([kept.id, lesson.id])
    assert (rows[kept.id]["kind"], rows[kept.id]["content"], rows[kept.id]["ticket_key"]) == ("fact", "Dự án cappybara: chạy python bằng py", ticket.key)
    assert rows[kept.id]["created_at"] == kept.created_at


async def test_ac1_chua_co_memory_tra_danh_sach_rong(client):
    response = await client.get("/api/memories")

    assert response.json() == []


async def test_ac2_bo_memory_khong_con_trong_prompt_hay_tim_kiem(office, client):
    ai = await office.ensure_ai()
    memory = await office.memory.add(ai, "Hook báo office sắp restart thì dừng lượt", scope=MemoryScope.SHARED, created_by="Minions")

    response = await client.post(f"/api/memories/{memory.id}/forget")

    assert response.status_code == 200
    assert await office.memory.search(ai, "restart") == []
    assert await office.memory.context_for(ai, "restart") == []


async def test_ac2_bo_memory_ghi_audit_nguoi_bo(office, client):
    ai = await office.ensure_ai()
    memory = await office.memory.add(ai, "Hook báo office sắp restart thì dừng lượt", created_by="Minions")

    await client.post(f"/api/memories/{memory.id}/forget")

    row = await office.db.fetchone("SELECT target, outcome, detail_json FROM audit_log WHERE action = 'memory:forget'")
    assert (row["target"], row["outcome"]) == (str(memory.id), "deleted")
    assert json.loads(row["detail_json"]) == {"by": "user", "content": "Hook báo office sắp restart thì dừng lượt"}


async def test_ac2_thieu_header_csrf_bi_chan_403(office, client):
    ai = await office.ensure_ai()
    memory = await office.memory.add(ai, "Hook báo office sắp restart thì dừng lượt", created_by="Minions")

    response = await client.post(f"/api/memories/{memory.id}/forget", headers={"X-Requested-With": ""})

    assert response.status_code == 403
    assert [m["id"] for m in await office.memory.active()] == [memory.id]


async def test_ac2_bo_lan_hai_tra_404(office, client):
    ai = await office.ensure_ai()
    memory = await office.memory.add(ai, "Hook báo office sắp restart thì dừng lượt", created_by="Minions")
    await client.post(f"/api/memories/{memory.id}/forget")

    response = await client.post(f"/api/memories/{memory.id}/forget")

    assert response.status_code == 404


async def test_ac2_bo_memory_nhap_tra_404(office, client):
    ai = await office.ensure_ai()
    draft = await office.memory.add(ai, "Nháp chưa ai xác nhận", created_by="Minions", draft=True)

    response = await client.post(f"/api/memories/{draft.id}/forget")

    assert response.status_code == 404


def memory(id_: int, content: str) -> dict[str, Any]:
    return {"id": id_, "kind": "lesson", "scope": "shared", "content": content, "owner": None, "ticket_key": "AO-98", "created_at": "2026-12-20T10:00:00Z"}


class MemoryOffice(FakeOffice):
    """The Kiến thức page's API: no KB item, no docs repo, two memories; "Bỏ" removes one."""

    def __init__(self) -> None:
        super().__init__([])
        self.memories = [memory(36, "Hook báo office sắp restart thì dừng lượt ngay"), memory(10, "Dự án cappybara: chạy python bằng py")]
        self.forgotten: list[int] = []

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE):].split("?")[0]
        if url == "/api/kb":
            await route.fulfill(json=[])
        elif url == "/api/docs-repo":
            await route.fulfill(json={"enabled": False})
        elif url == "/api/memories":
            await route.fulfill(json=self.memories)
        elif url.startswith("/api/memories/") and url.endswith("/forget"):
            memory_id = int(url.split("/")[3])
            self.forgotten.append(memory_id)
            self.memories = [m for m in self.memories if m["id"] != memory_id]
            await route.fulfill(json={"ok": True, "id": memory_id})
        else:
            await super().handle(route)


async def test_ac3_trang_kien_thuc_liet_ke_memory(browser):
    office = MemoryOffice()
    page = await open_page(browser, office, focus=None)

    await page.locator('#sidebar button[data-page="kb"]').click()

    rows = page.locator("[data-memories] tr[data-memory]")
    await expect(rows).to_have_count(2)
    await expect(rows.first).to_contain_text("Hook báo office sắp restart thì dừng lượt ngay")
    await expect(rows.first).to_contain_text("AO-98")


async def test_ac3_bam_bo_roi_xac_nhan_dong_bien_mat(browser):
    office = MemoryOffice()
    page = await open_page(browser, office, focus=None)
    await page.locator('#sidebar button[data-page="kb"]').click()
    page.once("dialog", lambda dialog: dialog.accept())

    await page.locator('[data-memory="36"]').get_by_role("button", name="Bỏ").click()

    await expect(page.locator('[data-memory="36"]')).to_have_count(0)
    await expect(page.locator('[data-memory="10"]')).to_have_count(1)
    assert office.forgotten == [36]


async def test_ac3_huy_o_hop_xac_nhan_khong_goi_api(browser):
    office = MemoryOffice()
    page = await open_page(browser, office, focus=None)
    await page.locator('#sidebar button[data-page="kb"]').click()
    page.once("dialog", lambda dialog: dialog.dismiss())

    await page.locator('[data-memory="36"]').get_by_role("button", name="Bỏ").click()

    await expect(page.locator('[data-memory="36"]')).to_have_count(1)
    assert office.forgotten == []
