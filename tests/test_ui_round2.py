"""AO-103: the team page's second UI round in a real browser — Settings › AI as one block with one "Lưu", one model
picker everywhere, the large UI evidence picture, ticket keys on tabs, the sidebar's icon row, Vietnamese stage and
side panel names, the first steps screen. The page is the real one; the office's API is the fake of AO-72."""

from __future__ import annotations

import asyncio
import json
import struct
import zlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from playwright.async_api import Browser, Page, Route, expect

from .test_answered_cards import BASE, browser  # noqa: F401  (fixture)
from .test_ui_overhaul import KEY, PROVIDERS, FakeOffice, provider, shot

KIRO_SONNET = {"value": "claude-sonnet-4.5", "name": "Claude Sonnet 4.5"}
KIRO_OPUS = {"value": "claude-opus-4.5", "name": "Claude Opus 4.5"}
PROJECT = {"id": "p1", "name": "actor-office", "path": "F:/repo"}
OLLAMA_QWEN = provider("ollama", {"qwen": {"tools": True}}, key=False, base_url="http://localhost:11434/v1")
STAGE_MODELS = {"reviewer": "", "close": "", "pr": ""}


def png(width: int, height: int) -> bytes:
    """A grey PNG of that size: the picture a UI evidence artifact serves."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + b"\x80" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


class RoundTwoOffice(FakeOffice):
    """Keeps what Settings › AI saves (a reload shows it); POST /api/setup/ai/kiro-models finds `kiro_found` too.
    `pictures` are the artifacts the ticket's UI evidence serves, by id → (width, height)."""

    def __init__(self) -> None:
        super().__init__()
        self.ai: dict[str, Any] = {"model": "sonnet", "effort": "", "learn_model": "haiku"}
        self.stage_models = dict(STAGE_MODELS)
        self.kiro_models = [KIRO_SONNET]
        self.kiro_found = [KIRO_SONNET, KIRO_OPUS]
        self.providers: list[dict[str, Any]] = list(PROVIDERS)
        self.projects: list[dict[str, Any]] = [PROJECT]
        self.claude_token = True
        self.ticket_stage = "build"
        self.stages: list[dict[str, Any]] = [{"id": "plan", "title": "Lên kế hoạch"}, {"id": "build", "title": "Làm", "gate": None}]
        self.pictures: dict[str, tuple[int, int]] = {}

    def stage(self) -> dict[str, Any]:
        answer = super().stage()
        answer["status"]["stage"] = self.ticket_stage
        answer["template"]["stages"] = self.stages
        answer["marks"] = {"plan": "past", self.ticket_stage: "cur"}
        evidence = [{"id": "AC-8", "title": "Ảnh mở to", "shots": [{"id": shot_id, "name": f"{shot_id}.png", "caption": shot_id} for shot_id in self.pictures], "reasons": []}]
        answer["ui_evidence"] = evidence if self.pictures else []
        return answer

    def answers(self) -> dict[str, Any]:
        answers = super().answers()
        setup = answers["/api/setup"]
        setup["ai"].update(self.ai, stage_models=self.stage_models, kiro={"models": self.kiro_models})
        setup["projects"] = self.projects
        setup["connections"] = {"telegram": {}, "claude_token": {"configured": self.claude_token}, "claude_api_key": {"configured": False}}
        [models] = [a for a in answers["/api/connections"] if a["name"] == "openai_compatible"]
        models["connections"] = self.providers
        answers[f"/api/tickets/{KEY}"]["ticket"]["stage"] = self.ticket_stage
        answers["/api/kb"] = []
        answers["/api/memories"] = []
        return answers

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE) :].split("?")[0]
        method = route.request.method
        artifact = next((shot_id for shot_id in self.pictures if url.endswith(f"/artifacts/{shot_id}/file")), None)
        if artifact:
            await route.fulfill(body=png(*self.pictures[artifact]), content_type="image/png")
            return
        if method == "POST" and url not in self.fail:
            body = route.request.post_data_json
            if url == "/api/setup/ai":
                self.ai.update(model=body["model"], effort=body["effort"])
            elif url == "/api/setup/learn":
                self.ai["learn_model"] = body["model"]
            elif url == "/api/setup/stage-models":
                self.stage_models.update(body["stage_models"])
            elif url == "/api/setup/ai/kiro-models":
                self.kiro_models = self.kiro_found
        await super().handle(route)


@pytest.fixture
def office() -> RoundTwoOffice:
    return RoundTwoOffice()


async def open_team(browser: Browser, office: FakeOffice, *, opened: list[str] | None = None, focus: str = "", size: tuple[int, int] = (1536, 722)) -> Page:  # noqa: F811
    page = await browser.new_page(viewport={"width": size[0], "height": size[1]})
    tabs = json.dumps(json.dumps(opened or []))
    await page.add_init_script(f"localStorage.setItem('ao.open', {tabs}); localStorage.setItem('ao.focus', {json.dumps(focus)});")
    await page.route(f"{BASE}/**", office.handle)
    await page.route_web_socket("**/api/ws", lambda ws: None)
    await page.goto(f"{BASE}/team")
    return page


async def posted(office: FakeOffice, count: int) -> None:
    async with asyncio.timeout(5):
        while len(office.posted) < count:
            await asyncio.sleep(0.02)


@pytest.fixture
async def settings(browser, office: RoundTwoOffice) -> AsyncIterator[Page]:  # noqa: F811
    page = await open_team(browser, office)
    await page.click('[data-page="setup"]')
    await page.locator("[data-ai-block]").wait_for()
    yield page
    await page.close()


# ---- AC-1: one model box with its picker button on the same row -----------------------------------------------------


async def test_ac1_ai_block_has_one_model_one_effort_one_learn_model_and_no_kiro_box(settings: Page) -> None:
    block = settings.locator("[data-ai-block]")
    await shot(settings, "ao103-ac1-settings-ai")

    found = [await block.locator(s).count() for s in ('[data-ai="model"]', '[data-ai="effort"]', "[data-learn-model]", '[data-ai="kiro"]', "text=Lấy model từ Kiro")]

    assert found == [1, 1, 1, 0, 0]  # TC-1


async def test_ac1_picker_button_sits_on_the_row_of_its_box_and_no_label_overlaps(settings: Page) -> None:
    layout = await settings.evaluate("""() => {
      const box = (el) => el.getBoundingClientRect();
      const fields = [...document.querySelectorAll('[data-ai-block] .model-field')].map((f) => Math.abs(box(f.querySelector('select')).top - box(f.querySelector('[data-model-browse]')).top));
      const labels = [...document.querySelectorAll('[data-ai-block] .form label')].map(box);
      const overlaps = labels.flatMap((a, i) => labels.slice(i + 1).filter((b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom));
      return { worst: Math.max(...fields), fields: fields.length, overlaps: overlaps.length };
    }""")

    assert layout == {"worst": pytest.approx(0, abs=4), "fields": 5, "overlaps": 0}  # TC-2


# ---- AC-2: Kiro's models are in the picker, which reloads them ---------------------------------------------------------


async def open_ai_picker(page: Page) -> None:
    await page.click('[data-ai-block] .model-field:has([data-ai="model"]) [data-model-browse]')
    await page.locator("#model-browser").wait_for()


async def test_ac2_reload_kiro_models_adds_them_and_keeps_unsaved_choices(settings: Page, office: RoundTwoOffice) -> None:
    await settings.select_option('[data-ai="effort"]', "high")
    await open_ai_picker(settings)
    await expect(settings.locator('[data-model-pick="kiro:claude-sonnet-4.5"]')).to_be_visible()

    await settings.click("[data-kiro-reload]")

    await expect(settings.locator('[data-model-pick="kiro:claude-opus-4.5"]')).to_be_visible()
    await shot(settings, "ao103-ac2-kiro-reload")
    assert (office.posted, await settings.locator('[data-ai="effort"]').input_value()) == ([("/api/setup/ai/kiro-models", None)], "high")  # TC-3


async def test_ac2_failed_kiro_reload_says_why_and_keeps_the_list(settings: Page, office: RoundTwoOffice) -> None:
    office.fail.add("/api/setup/ai/kiro-models")
    await open_ai_picker(settings)

    await settings.click("[data-kiro-reload]")

    await expect(settings.locator("[data-kiro-error]")).to_have_text("Không lấy được model Kiro: office không trả lời")
    await expect(settings.locator('[data-model-pick="kiro:claude-sonnet-4.5"]')).to_be_visible()  # TC-4


async def test_ac2_a_kiro_id_typed_in_the_search_is_chosen(settings: Page) -> None:
    await open_ai_picker(settings)
    await settings.fill("[data-model-q]", "claude-sonnet-4.6")

    await settings.click('[data-model-pick="kiro:claude-sonnet-4.6"]')

    await expect(settings.locator('[data-ai="model"]')).to_have_value("kiro:claude-sonnet-4.6")  # TC-5


# ---- AC-3 / AC-4: one "Lưu" for the block, on only when something changed ----------------------------------------------


async def test_ac3_unchanged_block_has_one_save_button_turned_off(settings: Page) -> None:
    buttons = settings.locator("[data-ai-block] button", has_text="Lưu")

    await expect(buttons).to_have_count(1)
    await expect(buttons).to_be_disabled()  # TC-6


async def test_ac3_save_turns_on_with_a_change_and_off_when_put_back(settings: Page) -> None:
    await settings.select_option('[data-ai="effort"]', "high")
    await expect(settings.locator("[data-save-ai]")).to_be_enabled()

    await settings.select_option('[data-ai="effort"]', "")

    await expect(settings.locator("[data-save-ai]")).to_be_disabled()  # TC-7


async def test_ac4_save_sends_the_four_changes_and_a_reload_shows_them(settings: Page, office: RoundTwoOffice) -> None:
    await settings.select_option('[data-ai="model"]', "opus")
    await settings.select_option('[data-ai="effort"]', "high")
    await settings.select_option("[data-learn-model]", "sonnet")
    await settings.select_option('[data-stage-model="reviewer"]', "haiku")

    await settings.click("[data-save-ai]")

    await expect(settings.locator("[data-ai-saved]")).to_have_text("Đã lưu")
    await expect(settings.locator("[data-save-ai]")).to_be_disabled()
    await shot(settings, "ao103-ac4-saved")
    assert office.posted == [
        ("/api/setup/ai", {"model": "opus", "effort": "high"}),
        ("/api/setup/learn", {"model": "sonnet"}),
        ("/api/setup/stage-models", {"stage_models": {"reviewer": "haiku"}}),
    ]  # TC-8


async def test_ac4_after_save_a_reload_shows_the_saved_values(settings: Page) -> None:
    await settings.select_option('[data-ai="model"]', "opus")
    await settings.select_option('[data-ai="effort"]', "high")
    await settings.select_option("[data-learn-model]", "sonnet")
    await settings.select_option('[data-stage-model="reviewer"]', "haiku")
    await settings.click("[data-save-ai]")
    await expect(settings.locator("[data-ai-saved]")).to_have_text("Đã lưu")

    await settings.reload()
    await settings.click('[data-page="setup"]')

    values = [await settings.locator(s).input_value() for s in ('[data-ai="model"]', '[data-ai="effort"]', "[data-learn-model]", '[data-stage-model="reviewer"]')]
    assert values == ["opus", "high", "sonnet", "haiku"]  # TC-8


async def test_ac4_changing_only_one_stage_sends_only_that_stage(settings: Page, office: RoundTwoOffice) -> None:
    await settings.select_option('[data-stage-model="close"]', "haiku")

    await settings.click("[data-save-ai]")

    await expect(settings.locator("[data-ai-saved]")).to_have_text("Đã lưu")
    assert office.posted == [("/api/setup/stage-models", {"stage_models": {"close": "haiku"}})]  # TC-9


async def test_ac4_a_failed_part_says_so_and_leaves_save_on(settings: Page, office: RoundTwoOffice) -> None:
    office.fail.add("/api/setup/learn")
    await settings.select_option("[data-learn-model]", "sonnet")

    await settings.click("[data-save-ai]")

    await expect(settings.locator("[data-ai-saved]")).to_have_text("Chưa lưu xong: office không trả lời")
    await expect(settings.locator("[data-save-ai]")).to_be_enabled()  # TC-10


# ---- AC-5: the new-task form picks a provider's model -------------------------------------------------------------------


async def open_new_task(browser: Browser, office: RoundTwoOffice) -> Page:  # noqa: F811
    page = await open_team(browser, office)
    await page.keyboard.press("n")
    await page.locator('[data-f="model"]').wait_for()
    await page.click('.model-field:has([data-f="model"]) [data-model-browse]')
    return page


async def test_ac5_new_task_with_a_picked_provider_model_sends_it(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    office.providers = [OLLAMA_QWEN]
    page = await open_new_task(browser, office)
    await shot(page, "ao103-ac5-new-task-picker")
    await page.click('[data-model-pick="ollama:qwen"]')
    await page.fill('[data-f="title"]', "Thêm trang báo cáo doanh thu")

    await page.click("[data-create-task]")

    await posted(office, 1)
    [(url, body)] = office.posted
    assert (url, body["model"]) == ("/api/tasks", "ollama:qwen")  # TC-11
    await page.close()


async def test_ac5_a_provider_turned_off_cannot_be_picked(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    office.providers = [{**OLLAMA_QWEN, "enabled": False}]
    page = await open_new_task(browser, office)
    row = page.locator(".model-row", has=page.locator('[data-model-pick="ollama:qwen"]'))

    await expect(row.locator("[data-model-pick]")).to_be_disabled()
    await expect(row).to_contain_text("đang tắt")  # TC-12
    await page.close()


# ---- AC-8: a UI evidence picture opens large ----------------------------------------------------------------------------


async def open_evidence(browser: Browser, office: RoundTwoOffice, picture: tuple[int, int], width: int) -> Page:  # noqa: F811
    office.ticket_stage = "pr"
    office.pictures = {"anh": picture}
    page = await open_team(browser, office, opened=[KEY], focus=KEY, size=(width, 900))
    await page.click('[data-shot*="/artifacts/anh/file"]')
    await page.locator("#lightbox img").wait_for()
    await page.wait_for_function("() => document.querySelector('#lightbox img').complete")
    return page


async def shown_size(page: Page) -> tuple[int, int]:
    return tuple(await page.evaluate("() => { const r = document.querySelector('#lightbox img').getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; }"))


@pytest.mark.parametrize(("width", "size"), [(1600, (1536, 722)), (1280, (1232, 579))], ids=["window_wider", "window_narrower"])
async def test_ac8_large_picture_opens_at_its_size_at_most_the_window(browser, office: RoundTwoOffice, width: int, size: tuple[int, int]) -> None:  # noqa: F811
    page = await open_evidence(browser, office, (1536, 722), width)

    found = await shown_size(page)

    await shot(page, f"ao103-ac8-lightbox-{width}")
    assert found == size  # TC-17
    await page.close()


async def test_ac8_small_picture_is_not_blown_up(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_evidence(browser, office, (300, 200), 1600)

    found = await shown_size(page)

    assert found == (300, 200)  # TC-18
    await page.close()


async def test_ac8_escape_closes_the_picture_and_leaves_the_pane(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_evidence(browser, office, (1536, 722), 1600)

    await page.keyboard.press("Escape")

    await expect(page.locator("#lightbox")).to_have_count(0)
    await expect(page.locator("[data-ticket-models]")).to_be_visible()  # TC-19
    await page.close()


async def test_ac8_close_button_closes_the_picture(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_evidence(browser, office, (1536, 722), 1600)

    await page.click("[data-lightbox-close]")

    await expect(page.locator("#lightbox")).to_have_count(0)  # TC-19
    await page.close()


# ---- AC-9: each tab shows its ticket key ----------------------------------------------------------------------------------


def board_ticket(key: str, title: str) -> dict[str, Any]:
    return {"ticket": key, "id": int(key.split("-")[1]), "title": title, "status": "idle", "stage_title": "Làm", "updated_at": "2026-12-20T09:00:00Z"}


async def open_three_tabs(browser: Browser, office: RoundTwoOffice, title: str) -> Page:  # noqa: F811
    office.tickets = [board_ticket("AO-101", "Model cho bản open source"), board_ticket("AO-103", title), board_ticket(KEY, "Làm lại UI/UX")]
    page = await open_team(browser, office, opened=["AO-101", "AO-103", KEY], focus=KEY)
    await expect(page.locator(".tab")).to_have_count(3)
    return page


async def test_ac9_tabs_show_the_ticket_key_before_the_title(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_three_tabs(browser, office, "UI/UX vòng 2 cho bản open source")
    await shot(page, "ao103-ac9-tabs")

    keys = await page.locator(".tab .key").all_text_contents()
    tooltip = await page.locator('.tab[data-tab="AO-103"]').get_attribute("title")

    assert (keys, tooltip) == (["AO-101", "AO-103", KEY], "AO-103 · UI/UX vòng 2 cho bản open source")  # TC-20
    await page.close()


async def test_ac9_long_title_is_cut_but_the_key_stays_whole(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_three_tabs(browser, office, "Sửa bố cục Cài đặt " * 11)

    cut = await page.evaluate("""() => { const tab = document.querySelector('.tab[data-tab="AO-103"]');
      const [key, name] = [tab.querySelector('.key'), tab.querySelector('.name')];
      return [key.scrollWidth > key.clientWidth, name.scrollWidth > name.clientWidth, getComputedStyle(name).textOverflow]; }""")

    assert cut == [False, True, "ellipsis"]  # TC-21
    await page.close()


# ---- AC-10 / AC-11: the sidebar's foot is one row of icons; keys and pages still work ------------------------------------

FOOT = ["Cần tôi", "Số đo", "Rules", "Kiến thức", "Kết nối", "Chuẩn tài liệu", "Cài đặt"]


async def test_ac10_foot_has_seven_icon_buttons_on_one_row(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_team(browser, office)
    buttons = page.locator(".side-nav button")
    await expect(buttons).to_have_count(7)
    await shot(page, "ao103-ac10-sidebar-foot")

    found = await buttons.evaluate_all("(els) => els.map((b) => [b.getAttribute('aria-label'), Math.round(b.getBoundingClientRect().top), !!b.querySelector('svg')])")

    labels, tops, svgs = zip(*found, strict=True)
    assert (list(labels), len(set(tops)), set(svgs)) == (FOOT, 1, {True})  # TC-22
    await page.close()


@pytest.mark.parametrize(("waiting", "badges"), [(0, []), (3, ["3"])], ids=["none", "three"])
async def test_ac10_needs_you_shows_its_count_as_a_badge(browser, office: RoundTwoOffice, waiting: int, badges: list[str]) -> None:  # noqa: F811
    office.tickets = [{**board_ticket(f"AO-{n}", "Duyệt kế hoạch"), "needs_viewer": True} for n in range(1, waiting + 1)]
    page = await open_team(browser, office)
    await expect(page.locator(".side-nav button")).to_have_count(7)

    found = await page.locator('.side-nav [data-page="inbox"] .badge').all_text_contents()

    assert found == badges  # TC-23
    await page.close()


@pytest.mark.parametrize(("page_name", "title"), [("inbox", "Cần tôi"), ("metrics", "Số đo kết quả"), ("kb", "Kiến thức"), ("connections", "Kết nối"), ("setup", "Cài đặt")])
async def test_ac11_each_foot_button_opens_its_page(browser, office: RoundTwoOffice, page_name: str, title: str) -> None:  # noqa: F811
    page = await open_team(browser, office)

    await page.click(f'.side-nav [data-page="{page_name}"]')

    await expect(page.locator(".sheet-head h2")).to_have_text(title)  # TC-24
    await page.close()


@pytest.mark.parametrize(("key", "title"), [("n", "Giao việc mới cho AI"), ("?", "Phím tắt")])
async def test_ac11_shortcuts_still_open_their_page(browser, office: RoundTwoOffice, key: str, title: str) -> None:  # noqa: F811
    page = await open_team(browser, office)
    await expect(page.locator(".side-nav button")).to_have_count(7)

    await page.keyboard.press(key)

    await expect(page.locator(".sheet-head h2")).to_have_text(title)  # TC-24
    await page.close()


async def test_ac11_keys_typed_in_the_chat_box_stay_text(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_team(browser, office)
    await page.click("[data-chat-input]")

    await page.keyboard.type("n?")

    await expect(page.locator("[data-chat-input]")).to_have_value("n?")
    await expect(page.locator("#overlay")).to_be_hidden()  # TC-37
    await page.close()


# ---- AC-12: Vietnamese stage and side panel names, the code in the tooltip ------------------------------------------------


async def test_ac12_stepper_shows_the_vietnamese_stage_with_its_code_as_tooltip(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_team(browser, office, opened=[KEY], focus=KEY)
    step = page.locator(".stepper span.cur")
    await expect(step).to_have_text("Làm")
    await shot(page, "ao103-ac12-pane")

    assert await step.get_attribute("title") == "build"  # TC-25
    await page.close()


async def test_ac12_side_panel_switches_read_vietnamese_with_their_code(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    page = await open_team(browser, office, opened=[KEY], focus=KEY)
    switches = page.locator("#side [data-side]:not(.side-hide)")
    await expect(switches).to_have_count(6)

    found = await switches.evaluate_all("(els) => els.map((b) => [b.getAttribute('aria-label'), b.getAttribute('title')])")

    assert found == [
        ["Tệp", "Tệp (files)"],
        ["Thay đổi", "Thay đổi (changes)"],
        ["Hồ sơ", "Hồ sơ (dossier)"],
        ["Nguồn", "Nguồn (sources)"],
        ["Quy tắc", "Quy tắc (rules)"],
        ["Truy cập", "Truy cập (access)"],
    ]  # TC-25
    await page.close()


async def test_ac12_stage_without_a_vietnamese_name_shows_its_code(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    office.stages = [{"id": "build", "title": "Làm"}, {"id": "qa"}]
    page = await open_team(browser, office, opened=[KEY], focus=KEY)
    await expect(page.locator(".stepper span")).to_have_count(2)

    assert await page.locator(".stepper span").all_text_contents() == ["Làm", "qa"]  # TC-26
    await page.close()


# ---- AC-13..15: the first steps screen ------------------------------------------------------------------------------------


def empty_office(office: RoundTwoOffice) -> None:
    office.projects, office.providers, office.claude_token, office.kiro_models, office.tickets = [], [], False, [], []


async def test_ac13_empty_office_shows_three_steps_none_done(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    empty_office(office)
    page = await open_team(browser, office)
    steps = page.locator("[data-welcome] .step")
    await expect(steps).to_have_count(3)
    await shot(page, "ao103-ac13-welcome")

    found = (await page.locator("[data-welcome] .step.ok").count(), await steps.evaluate_all("(els) => els.map((e) => e.dataset.step)"))

    assert found == (0, ["project", "model", "task"])  # TC-31, TC-35 (a fresh browser: nothing in localStorage)
    await page.close()


async def test_ac13_project_without_a_model_ticks_step_one_and_still_shows(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    empty_office(office)
    office.projects = [PROJECT]
    page = await open_team(browser, office)
    await expect(page.locator("[data-welcome] .step")).to_have_count(3)

    done = await page.locator("[data-welcome] .step.ok").evaluate_all("(els) => els.map((e) => e.dataset.step)")

    assert done == ["project"]  # TC-32
    await page.close()


@pytest.mark.parametrize(
    ("step", "opened"),
    [("project", "[data-setup-projects]"), ("model", '[data-conn-group="models"] + .conn-detail .conn-detail-head'), ("task", '[data-f="title"]')],
)
async def test_ac13_each_step_button_opens_its_page(browser, office: RoundTwoOffice, step: str, opened: str) -> None:  # noqa: F811
    empty_office(office)
    page = await open_team(browser, office)

    await page.click(f'[data-welcome] [data-step="{step}"] button')

    await expect(page.locator(opened)).to_be_visible()  # TC-33
    await page.close()


async def test_ac14_hidden_screen_stays_hidden_after_a_reload(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    empty_office(office)
    page = await open_team(browser, office)
    await page.click("[data-welcome-hide]")
    await expect(page.locator("[data-welcome]")).to_have_count(0)

    await page.reload()
    await page.wait_for_load_state("networkidle")

    await expect(page.locator("[data-welcome]")).to_have_count(0)  # TC-34
    await page.close()


async def test_ac15_project_and_claude_signed_in_show_no_screen(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    empty_office(office)
    office.projects, office.claude_token = [PROJECT], True
    page = await open_team(browser, office)
    await page.wait_for_load_state("networkidle")

    await expect(page.locator("[data-welcome]")).to_have_count(0)  # TC-36
    await page.close()


async def test_ac15_project_and_a_ready_provider_show_no_screen(browser, office: RoundTwoOffice) -> None:  # noqa: F811
    empty_office(office)
    office.projects, office.providers = [PROJECT], [provider("deepseek", {"deepseek-chat": {}}, base_url="https://api.deepseek.com")]
    page = await open_team(browser, office)
    await page.wait_for_load_state("networkidle")

    await expect(page.locator("[data-welcome]")).to_have_count(0)  # TC-38
    await page.close()
