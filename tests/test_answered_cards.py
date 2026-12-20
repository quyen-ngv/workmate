"""AO-38: the team page in a real browser — an answered card turns "answered" at once and stays put, the other cards
and the VIỆC list do not move under the mouse. The page is the real one (index.html, team.js, team.css); the office's
API and WebSocket are fakes held by the test (Playwright page.route / route_web_socket)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Page, Route, WebSocketRoute, async_playwright, expect

STATIC = Path(__file__).resolve().parents[1] / "src" / "minions" / "web" / "static" / "team"
BASE = "http://office.test"
TYPES = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
CHANNELS = ("chrome", "msedge")
KEY = "AO-38"


def question(id_: str, text: str = "Thứ tự danh sách VIỆC?", options: tuple[str, ...] = ("Giữ AO-15", "Sắp cố định")) -> dict[str, Any]:
    return {"id": id_, "kind": "question", "payload": {"asked_by": "Minions", "question": text, "options": list(options), "recommended": options[0]}}


def gate(id_: str) -> dict[str, Any]:
    return {"id": id_, "kind": "approve_stage", "payload": {"stage_title": "Lên kế hoạch", "summary": "Plan r1", "docs": [], "checks": []}}


def env_access(id_: str) -> dict[str, Any]:
    payload = {"level_label": "đọc", "resource": "pay-db", "env": "staging", "ttl_h": 2, "reason": "Đọc bảng refunds"}
    return {"id": id_, "kind": "env_access", "payload": payload}


def approve_tool(id_: str) -> dict[str, Any]:
    return {"id": id_, "kind": "approve_tool", "payload": {"tool": "Bash", "target": "npm test", "suggestions": []}}


def waive_check(id_: str) -> dict[str, Any]:
    payload = {"check": "ui_evidence", "stage_title": "Làm", "reason": "Không có giao diện", "failed": []}
    return {"id": id_, "kind": "waive_check", "payload": payload}


def round_limit(id_: str) -> dict[str, Any]:
    return {"id": id_, "kind": "round_limit", "payload": {"limit": 3, "stage_title": "Làm", "rounds": []}}


def proposal(id_: str) -> dict[str, Any]:
    items = [{"n": 1, "title": "Sửa thẻ trả lời", "description": "AC-1", "why": "bấm nhầm", "workflow": "code"},
             {"n": 2, "title": "Giữ thứ tự VIỆC", "description": "AC-9", "why": "mở nhầm", "workflow": "quick"}]
    return {"id": id_, "kind": "propose_tickets", "payload": {"proposed_by": "Minions", "items": items}}


def row(key: str, status: str = "idle", sub: str = "") -> dict[str, Any]:
    return {"ticket": key, "id": int(key.split("-")[1]), "title": f"Việc {key}", "status": status, "stage_title": "Làm",
            "doing": sub, "updated_at": "2026-12-19T09:00:00Z"}


class FakeOffice:
    """The office's API as the page sees it: the board, one ticket, the start chat, and how answers end."""

    def __init__(self, pending: list[dict[str, Any]], board: list[dict[str, Any]] | None = None) -> None:
        self.pending = pending
        self.board = board or [row(KEY, "needs_you")]
        self.chat_pending: list[dict[str, Any]] = []
        self.answers: list[tuple[str, dict[str, Any]]] = []
        self.fail: list[tuple[int, str] | None] = []  # what the next answers do: (status, error), None = network error
        self.held = asyncio.Event()  # cleared: the ticket's reload after an answer waits (the card must not wait)
        self.held.set()
        self.replied = asyncio.Event()  # cleared: an answer is stored but its reply waits
        self.replied.set()
        self.loads = 0  # times the page loaded the ticket
        self.ws: WebSocketRoute | None = None

    def push(self, kind: str, data: dict[str, Any]) -> None:
        assert self.ws is not None
        self.ws.send(json.dumps({"kind": kind, "data": data}))

    def detail(self) -> dict[str, Any]:
        ticket = {"id": 38, "key": KEY, "title": "Thẻ trả lời", "status": "in_progress", "stage": "build", "stage_template": "code"}
        return {"ticket": ticket, "pending": self.pending, "runs": [], "comments": [], "documents": [], "links": []}

    async def answer(self, route: Route, id_: str, body: dict[str, Any]) -> None:
        outcome = self.fail.pop(0) if self.fail else (200, "")
        if outcome is None:
            await route.abort()
            return
        status, error = outcome
        if status != 200:
            await route.fulfill(status=status, json={"error": error})
            return
        self.answers.append((id_, body))
        self.pending = [x for x in self.pending if x["id"] != id_]
        self.chat_pending = [x for x in self.chat_pending if x["id"] != id_]
        await self.replied.wait()
        await route.fulfill(json={"ok": True, "response": {"created": ["AO-40", "AO-41"]}})

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE):].split("?")[0]
        if url == "/team":
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("{{v}}", "1")
            await route.fulfill(body=html, content_type="text/html")
        elif url.startswith("/static/team/"):
            path = STATIC / url.removeprefix("/static/team/")
            await route.fulfill(body=path.read_bytes(), content_type=TYPES.get(path.suffix, "application/octet-stream"))
        elif url == "/api/board":
            await route.fulfill(json={"teams": [], "tickets": self.board, "needs_you": 0, "closed_count": 0, "done_count": 0, "cancelled_count": 0})
        elif url == f"/api/tickets/{KEY}":
            await self.held.wait()
            await route.fulfill(json=self.detail())
            self.loads += 1
        elif url == "/api/copilot":
            await route.fulfill(json={"conversation": {"id": "c1"}, "ai": {"name": "Minions"}, "messages": [], "pending": self.chat_pending, "thinking": False})
        elif url.startswith("/api/interactions/") and url.endswith("/answer"):
            await self.answer(route, url.split("/")[3], route.request.post_data_json)
        elif url.startswith("/api/runs/"):
            await route.fulfill(json=[])
        else:
            await route.fulfill(json={})


@pytest.fixture
async def browser() -> AsyncIterator[Browser]:
    async with async_playwright() as pw:
        errors = []
        for channel in CHANNELS:
            try:
                found = await pw.chromium.launch(channel=channel, headless=True)
            except Exception as exc:  # this channel is not installed: try the next one
                errors.append(str(exc).splitlines()[0])
                continue
            yield found
            await found.close()
            return
        pytest.skip(f"no Chrome or Edge: {errors}")


async def open_page(browser: Browser, office: FakeOffice, *, focus: str | None = KEY) -> Page:
    page = await browser.new_page(viewport={"width": 1280, "height": 900})
    opened = [focus] if focus else []
    await page.add_init_script(f"localStorage.setItem('ao.open', {json.dumps(json.dumps(opened))}); localStorage.setItem('ao.focus', {json.dumps(focus or '')}); localStorage.setItem('ao.side', '');")
    await page.route(f"{BASE}/**", office.handle)

    def connected(ws: WebSocketRoute) -> None:
        office.ws = ws

    await page.route_web_socket("**/api/ws", connected)
    await page.goto(f"{BASE}/team")
    await expect(page.locator("#sidebar .tk").first).to_be_visible()
    if focus == KEY:  # the ticket is drawn before a test holds its next reload
        await reloaded(page, office, 0)
    return page


def card(page: Page, id_: str):
    return page.locator(f'[data-card="{id_}"]')


async def top(page: Page, id_: str) -> float:
    """The card's top on screen, found and measured in one step (a re-render in between would detach it)."""
    await card(page, id_).wait_for()
    return await page.evaluate("id => document.querySelector(`[data-card=\"${id}\"]`).getBoundingClientRect().top", id_)


async def reloaded(page: Page, office: FakeOffice, loads: int) -> None:
    """Wait until the page loaded the ticket more than `loads` times and drew it."""
    async with asyncio.timeout(5):
        while office.loads <= loads:
            await asyncio.sleep(0.02)
    await page.evaluate("() => new Promise((done) => setTimeout(done))")


async def board_reloaded(page: Page, office: FakeOffice, key: str, status: str) -> None:
    """A live event makes the page reload the board; wait until the row of `key` shows `status`."""
    office.push("ticket.updated", {"ticket_id": int(key.split("-")[1])})
    await expect(page.locator(f'#sidebar .tk[data-open="{key}"] .dot.{status}')).to_have_count(1)


# ---- AC-1: the card turns "answered" at once ----------------------------------------------------------------------


async def test_ac1_bam_dap_an_the_hien_da_tra_loi_truoc_khi_tai_lai_ticket_xong(browser):
    office = FakeOffice([question("q1")])
    page = await open_page(browser, office)
    office.held.clear()

    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()

    await expect(card(page, "q1").locator(".card-done")).to_have_text("Đã trả lời: Giữ AO-15 · Owner")
    await expect(card(page, "q1").locator(".card-done svg")).to_have_count(1)
    await expect(card(page, "q1").locator("button:enabled")).to_have_count(0)
    office.held.set()


async def test_ac1_tra_loi_bang_chu_lay_chu_da_go_lam_dap_an(browser):
    office = FakeOffice([question("q1")])
    page = await open_page(browser, office)

    await card(page, "q1").locator("textarea").fill("Giữ AO-15, thêm đóng băng")
    await card(page, "q1").locator("textarea").press("Enter")

    await expect(card(page, "q1").locator(".card-done")).to_have_text("Đã trả lời: Giữ AO-15, thêm đóng băng · Owner")


async def test_ac1_o_chu_rong_bam_enter_khong_gui_va_the_van_mo(browser):
    office = FakeOffice([question("q1")])
    page = await open_page(browser, office)

    await card(page, "q1").locator("textarea").press("Enter")

    await expect(card(page, "q1").get_by_role("button", name="Giữ AO-15")).to_be_enabled()
    assert office.answers == []


# ---- AC-2: a failed answer is told inside the card ----------------------------------------------------------------


async def test_ac2_post_tra_loi_409_the_van_mo_va_bao_loi_trong_the(browser):
    office = FakeOffice([question("q1")])
    office.fail = [(409, "already answered")]
    page = await open_page(browser, office)

    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()

    await expect(card(page, "q1").locator(".card-error")).to_have_text("already answered")
    await expect(card(page, "q1").locator(".card-error svg")).to_have_count(1)
    await expect(card(page, "q1").get_by_role("button", name="Giữ AO-15")).to_be_enabled()
    await expect(page.locator("#toasts .toast.err")).to_have_count(0)


async def test_ac2_loi_mang_roi_bam_lai_lan_hai_thi_the_da_tra_loi(browser):
    office = FakeOffice([question("q1")])
    office.fail = [None]
    page = await open_page(browser, office)
    answer = card(page, "q1").get_by_role("button", name="Giữ AO-15")
    await answer.click()
    await expect(card(page, "q1").locator(".card-error")).to_have_count(1)

    await answer.click()

    await expect(card(page, "q1").locator(".card-done")).to_have_text("Đã trả lời: Giữ AO-15 · Owner")


@pytest.mark.parametrize(("item", "button"), [(waive_check("w1"), "Đồng ý miễn"), (round_limit("r1"), "Cho thêm vòng")])
async def test_ac2_post_loi_ghi_chu_da_go_van_con_trong_the(browser, item, button):
    office = FakeOffice([item])
    office.fail = [(500, "office busy")]
    page = await open_page(browser, office)
    await card(page, item["id"]).locator("textarea").fill("Chỉ miễn lần này vì chưa có UI")

    await card(page, item["id"]).get_by_role("button", name=button).click()

    await expect(card(page, item["id"]).locator(".card-error")).to_have_text("office busy")
    await expect(card(page, item["id"]).locator("textarea")).to_have_value("Chỉ miễn lần này vì chưa có UI")


# ---- AC-3: every kind of card answered through /answer -----------------------------------------------------------


@pytest.mark.parametrize(
    ("item", "button"),
    [
        (gate("g1"), "Duyệt"),
        (env_access("e1"), "Cho phép"),
        (approve_tool("t1"), "Cho phép 1 lần"),
        (waive_check("w1"), "Không, sửa đi"),
        (round_limit("r1"), "Cho thêm vòng"),
        (proposal("p1"), "Tạo 2 ticket"),
    ],
)
async def test_ac3_bam_nut_tra_loi_cua_moi_loai_the_hien_nhan_nut_da_bam(browser, item, button):
    office = FakeOffice([item])
    page = await open_page(browser, office)

    await card(page, item["id"]).get_by_role("button", name=button, exact=True).click()

    await expect(card(page, item["id"]).locator(".card-done")).to_have_text(f"Đã trả lời: {button} · Owner")


async def test_ac3_bam_hoi_o_the_duyet_giai_doan_the_van_mo(browser):
    office = FakeOffice([gate("g1")])
    page = await open_page(browser, office)
    await card(page, "g1").locator("textarea").fill("Vì sao không dùng diff DOM?")

    await card(page, "g1").get_by_role("button", name="Hỏi").click()

    await expect(card(page, "g1").get_by_role("button", name="Duyệt")).to_be_enabled()
    await expect(card(page, "g1").locator(".card-done")).to_have_count(0)


async def test_ac3_bo_het_de_xuat_o_tro_chuyen_hien_da_tra_loi(browser):
    office = FakeOffice([])
    office.chat_pending = [proposal("p1")]
    page = await open_page(browser, office, focus=None)
    page.on("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))

    await card(page, "p1").get_by_role("button", name="Bỏ hết").click()

    await expect(card(page, "p1").locator(".card-done")).to_have_text("Đã trả lời: Bỏ hết · Owner")


# ---- AC-4 / AC-5: the answered card stays through re-renders, until the page reloads or the tab closes ---------------


async def test_ac4_su_kien_truc_tiep_ve_lai_pane_the_van_da_tra_loi_tai_cho_cu(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu thứ hai?")])
    page = await open_page(browser, office)
    loads = office.loads
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await reloaded(page, office, loads)
    before = await top(page, "q1")

    office.push("interaction.resolved", {"interaction": {"ticket_id": 38}})
    await reloaded(page, office, loads + 1)

    await expect(card(page, "q1").locator(".card-done")).to_have_text("Đã trả lời: Giữ AO-15 · Owner")
    assert await top(page, "q1") == before


async def test_ac4_ticket_tai_lai_truoc_khi_post_tra_ve_the_van_da_tra_loi_tai_cho_cu(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu thứ hai?")])
    page = await open_page(browser, office)
    before = (await top(page, "q1"), await top(page, "q2"))
    office.replied.clear()
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    async with asyncio.timeout(5):
        while not office.answers:
            await asyncio.sleep(0.02)
    loads = office.loads
    office.push("interaction.resolved", {"interaction": {"ticket_id": 38}})
    await reloaded(page, office, loads)  # the page drew pending=[q2] while the answer of q1 was on its way

    office.replied.set()

    await expect(card(page, "q1").locator(".card-done")).to_have_text("Đã trả lời: Giữ AO-15 · Owner")
    assert (await top(page, "q1"), await top(page, "q2")) == before


async def test_ac5_tai_lai_trang_the_da_tra_loi_khong_con(browser):
    office = FakeOffice([question("q1")])
    page = await open_page(browser, office)
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await expect(card(page, "q1").locator(".card-done")).to_have_count(1)

    await page.reload()

    await expect(page.locator(".pane .pane-title")).to_be_visible()
    await expect(page.locator(".card-done")).to_have_count(0)


async def test_ac5_dong_tab_roi_mo_lai_the_da_tra_loi_khong_con(browser):
    office = FakeOffice([question("q1")])
    page = await open_page(browser, office)
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await expect(card(page, "q1").locator(".card-done")).to_have_count(1)

    await page.locator(f'[data-close="{KEY}"]').click()
    await page.locator(f'#sidebar [data-open="{KEY}"]').click()

    await expect(page.locator(".pane .pane-title")).to_be_visible()
    await expect(page.locator(".card-done")).to_have_count(0)


# ---- AC-6 / AC-7 / AC-8: nothing moves under the mouse ---------------------------------------------------------------


async def test_ac6_tra_loi_the_dau_toa_do_hai_the_sau_khong_doi(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu hai?"), question("q3", "Câu ba?")])
    page = await open_page(browser, office)
    before = (await top(page, "q2"), await top(page, "q3"))
    loads = office.loads

    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await reloaded(page, office, loads)  # the ticket reloaded behind the card

    assert (await top(page, "q2"), await top(page, "q3")) == before


async def test_ac6_hai_the_tra_loi_the_cuoi_toa_do_the_dau_khong_doi(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu hai?")])
    page = await open_page(browser, office)
    before = await top(page, "q1")
    loads = office.loads

    await card(page, "q2").get_by_role("button", name="Giữ AO-15").click()
    await reloaded(page, office, loads)

    assert await top(page, "q1") == before


async def test_ac7_chuot_roi_vung_the_the_da_tra_loi_thu_gon_mot_dong(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu hai?")])
    page = await open_page(browser, office)
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await expect(card(page, "q1").locator(".card-done")).to_have_count(1)

    await page.mouse.move(640, 5)

    await expect(card(page, "q1")).to_have_class("card answered folded")
    box = await card(page, "q1").bounding_box()
    assert box is not None and box["height"] <= 40


async def test_ac7_chuot_di_giua_hai_the_the_da_tra_loi_chua_thu_gon(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu hai?")])
    page = await open_page(browser, office)
    await card(page, "q1").get_by_role("button", name="Giữ AO-15").click()
    await expect(card(page, "q1").locator(".card-done")).to_have_count(1)

    await card(page, "q2").hover()

    await expect(card(page, "q1").get_by_role("button", name="Giữ AO-15")).to_be_disabled()
    await expect(card(page, "q1")).not_to_have_class("card answered folded")


async def test_ac8_the_moi_khi_chuot_o_vung_the_nam_cuoi_va_the_cu_khong_doi_cho(browser):
    office = FakeOffice([question("q1"), question("q2", "Câu hai?")])
    page = await open_page(browser, office)
    await card(page, "q2").hover()
    before = (await top(page, "q1"), await top(page, "q2"))

    office.pending = [question("q3", "Câu mới?"), *office.pending]
    office.push("interaction.created", {"interaction": {"ticket_id": 38}})
    await expect(card(page, "q3")).to_have_count(1)

    assert await page.locator("[data-card]").evaluate_all("cards => cards.map((c) => c.dataset.card)") == ["q1", "q2", "q3"]
    assert (await top(page, "q1"), await top(page, "q2")) == before


async def test_ac8_vung_the_dang_cuon_the_moi_vao_phan_cuon_the_cu_khong_doi_cho(browser):
    office = FakeOffice([question(f"q{n}", f"Câu {n}?\n" * 4) for n in range(1, 9)])
    page = await open_page(browser, office)
    await card(page, "q1").hover()
    before = await top(page, "q1")

    office.pending = [*office.pending, question("q9", "Câu mới?")]
    office.push("interaction.created", {"interaction": {"ticket_id": 38}})
    await expect(card(page, "q9")).to_have_count(1)

    assert await top(page, "q1") == before
    await expect(card(page, "q9")).not_to_be_in_viewport()


# ---- AC-9 / AC-10: the VIỆC list keeps its order under the mouse -----------------------------------------------------


async def side_keys(page: Page) -> list[str]:
    return await page.locator("#sidebar .tk[data-open]").evaluate_all("rows => rows.map((r) => r.dataset.open)")


async def test_ac9_chuot_tren_danh_sach_thu_tu_giu_nguyen_trang_thai_cap_nhat_tai_cho(browser):
    office = FakeOffice([], board=[row("AO-1"), row("AO-2"), row("AO-3")])
    page = await open_page(browser, office)
    await page.locator('#sidebar [data-open="AO-2"]').hover()

    office.board = [row("AO-3", "working", "đang chạy test"), row("AO-1"), row("AO-2")]
    await board_reloaded(page, office, "AO-3", "working")

    assert await side_keys(page) == ["AO-1", "AO-2", "AO-3"]
    await expect(page.locator('#sidebar [data-open="AO-3"] .sub')).to_contain_text("đang chạy test")


async def test_ac10_chuot_roi_danh_sach_xep_theo_board_moi_nhat(browser):
    office = FakeOffice([], board=[row("AO-1"), row("AO-2"), row("AO-3")])
    page = await open_page(browser, office)
    await page.locator('#sidebar [data-open="AO-2"]').hover()
    office.board = [row("AO-3", "working"), row("AO-1"), row("AO-2")]
    await board_reloaded(page, office, "AO-3", "working")

    await page.mouse.move(900, 500)

    assert await side_keys(page) == ["AO-3", "AO-1", "AO-2"]


async def test_ac10_quay_lai_danh_sach_dong_bang_theo_thu_tu_vua_xep(browser):
    office = FakeOffice([], board=[row("AO-1"), row("AO-2"), row("AO-3")])
    page = await open_page(browser, office)
    await page.locator('#sidebar [data-open="AO-2"]').hover()
    office.board = [row("AO-3", "working"), row("AO-1"), row("AO-2")]
    await board_reloaded(page, office, "AO-3", "working")
    await page.mouse.move(900, 500)
    await page.locator('#sidebar [data-open="AO-1"]').hover()

    office.board = [row("AO-2", "needs_you"), row("AO-3", "working"), row("AO-1")]
    await board_reloaded(page, office, "AO-2", "needs_you")

    assert await side_keys(page) == ["AO-3", "AO-1", "AO-2"]
