"""AO-72: the team page in a real browser — the model picker, Kết nối › Model AI, loading / error states, keyboard
shortcuts, focus rings and a 768px window. The page is the real one; the office's API is a fake held by the test."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Browser, Page, Route, expect

from .test_answered_cards import BASE, STATIC, TYPES, browser  # noqa: F401  (fixture)

KEY = "AO-72"
DEEPSEEK = "openrouter:deepseek/deepseek-chat"
SHOTS = Path(__file__).resolve().parents[1] / ".ao-tmp" / "shots"


def provider(connection_id: str, models: dict[str, Any], *, key: bool = True, base_url: str = "https://openrouter.ai/api/v1") -> dict[str, Any]:
    return {"id": connection_id, "use": "openai_compatible", "enabled": True, "write": False, "description": "", "secret_ref": f"conn_{connection_id}" if key else None,
            "config": {"base_url": base_url, "models": models}, "health": {"state": "ok"}}


PROVIDERS = [
    provider("openrouter", {"deepseek/deepseek-chat": {"input_price": 0.27, "output_price": 1.1, "context_window": 64000, "tools": True, "reasoning": True},
                            "openai/gpt-5": {"input_price": 1.25, "output_price": 10, "context_window": 400000, "tools": True, "vision": True}}),
    provider("ollama", {"qwen2.5-coder:32b": {"input_price": 0, "output_price": 0, "context_window": 32768}}, key=False, base_url="http://localhost:11434/v1"),
    provider("mistral", {"mistral-large": {"input_price": 2, "output_price": 6}}, key=False, base_url="https://api.mistral.ai/v1"),
]
TEMPLATES = [
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com", "catalog": "deepseek", "key_url": "https://platform.deepseek.com/api_keys", "auth_header": "bearer",
     "note": "", "models": {"deepseek-v4-pro": {"input_price": 0.55, "output_price": 2.19, "context_window": 128000, "tools": True}, "deepseek-flash": {}}},
]
CLIS = [
    {"prefix": "kiro", "name": "Kiro", "executable": "kiro-cli", "install": "curl -fsSL https://cli.kiro.dev/install | bash", "sign_in": "kiro-cli login", "gates_tools": True, "state": "ready"},
    {"prefix": "goose", "name": "Goose", "executable": "goose", "install": "pipx install goose", "sign_in": "goose configure", "gates_tools": True, "state": "not_installed"},
]


class FakeOffice:
    """The office's API as these pages read it. `fail` names the paths that answer 500 until removed."""

    def __init__(self, tickets: list[dict[str, Any]] | None = None) -> None:
        self.tickets = [{"ticket": KEY, "id": 72, "title": "Làm lại UI/UX", "status": "idle", "stage_title": "Làm", "updated_at": "2026-12-20T09:00:00Z"}] if tickets is None else tickets
        self.fail: set[str] = set()
        self.posted: list[tuple[str, Any]] = []
        self.setup_loads = 0  # GET /api/setup: the Model sheet reads it each time it is drawn

    def stage(self) -> dict[str, Any]:
        stages = [{"id": "plan", "title": "Lên kế hoạch"}, {"id": "build", "title": "Làm"}]
        return {"status": {"ticket": KEY, "stage": "build", "steps": [], "usage": {"unmeasured": 1}, "ticket_usage": {"runs": 1, "unmeasured_runs": 1}}, "template": {"stages": stages}}

    def answers(self) -> dict[str, Any]:
        ticket = {"id": 72, "key": KEY, "title": "Làm lại UI/UX", "status": "in_progress", "stage": "build", "stage_template": "code", "models_json": None}
        ai = {"name": "Minions", "model": "sonnet", "effort": "", "efforts": ["low", "medium", "high"], "kiro": {"models": []}}
        return {
            "/api/board": {"teams": [], "tickets": self.tickets, "needs_you": 0, "closed_count": 0, "done_count": 0, "cancelled_count": 0},
            f"/api/tickets/{KEY}": {"ticket": ticket, "pending": [], "runs": [], "comments": [], "documents": [], "links": []},
            f"/api/tickets/{KEY}/stage": self.stage(),
            "/api/copilot": {"conversation": {"id": "c1"}, "ai": {"name": "Minions"}, "messages": [], "pending": [], "thinking": False},
            "/api/setup": {"ai": ai, "projects": [], "teams": [], "integrations": [], "connections": {"telegram": {}}, "budget": {}, "tests": {}},
            "/api/connections": [{"name": "jira_cloud", "title": "Jira", "capabilities": [], "config_schema": {}, "connections": []},
                                 {"name": "openai_compatible", "title": "Nhà cung cấp model", "capabilities": [],
                                  "config_schema": {"properties": {"base_url": {"type": "string"}}, "required": ["base_url"]},
                                  "secret_fields": ["api_key"], "optional_secret_fields": ["api_key"], "connections": PROVIDERS}],
            # AO-101: the cards of Kết nối › Model AI
            "/api/model-catalog": {"source": "https://models.dev/api.json", "updated": None, "providers": 16, "models": 1036, "templates": TEMPLATES},
            "/api/connections/local": [],
            "/api/setup/clis": CLIS,
            "/api/team": {"teams": [{"id": "t1", "name": "Team", "settings": {"model": None}}], "templates": ["code"], "template_titles": {}},
            "/api/self-improve": {"enabled": False, "problems": [], "tickets": [], "config": {}},
            "/api/metrics": {"tickets": 0, "closed": 0, "done": 0, "cancelled": 0, "open": 0, "merged": 0, "reopened": 0, "per_ticket": {}, "stages": [], "checks": [], "waits": {}},
        }

    async def handle(self, route: Route) -> None:
        url = route.request.url[len(BASE):].split("?")[0]
        if url == "/team":
            await route.fulfill(body=(STATIC / "index.html").read_text(encoding="utf-8").replace("{{v}}", "1"), content_type="text/html")
        elif url.startswith("/static/team/"):
            path = STATIC / url.removeprefix("/static/team/")
            await route.fulfill(body=path.read_bytes(), content_type=TYPES.get(path.suffix, "application/octet-stream"))
        elif url in self.fail:
            await route.fulfill(status=500, json={"error": "office không trả lời"})
        elif route.request.method == "DELETE":
            self.posted.append((f"DELETE {url}", None))
            await route.fulfill(json={})
        elif url.startswith("/api/connections/") and url.endswith("/test"):
            self.posted.append((url, None))
            await route.fulfill(json={"state": "ok", "detail": "2 model"})
        elif url == "/api/connections" and route.request.method == "POST":
            body = route.request.post_data_json
            self.posted.append((url, body))
            await route.fulfill(json={"id": body["id"], "use": body["use"]})
        elif route.request.method == "POST":
            self.posted.append((url, route.request.post_data_json))
            await route.fulfill(json={})
        else:
            self.setup_loads += url == "/api/setup"
            await route.fulfill(json=self.answers().get(url, {}))


async def drawn_again(page: Page, office: FakeOffice, loads: int) -> None:
    """Wait until the Model sheet read the setup more than `loads` times and drew itself again."""
    async with asyncio.timeout(5):
        while office.setup_loads <= loads:
            await asyncio.sleep(0.02)
    await page.locator('[data-tm-model="plan"]').wait_for()


@pytest.fixture
def office() -> FakeOffice:
    return FakeOffice()


async def open_page(browser: Browser, office: FakeOffice, *, width: int = 1280, focus: str | None = KEY) -> Page:
    page = await browser.new_page(viewport={"width": width, "height": 900})
    opened = [focus] if focus else []
    await page.add_init_script(f"localStorage.setItem('ao.open', {json.dumps(json.dumps(opened))}); localStorage.setItem('ao.focus', {json.dumps(focus or '')});")
    await page.route(f"{BASE}/**", office.handle)
    await page.route_web_socket("**/api/ws", lambda ws: None)
    await page.goto(f"{BASE}/team")
    return page


async def shot(page: Page, name: str) -> None:
    """A picture for the people at the gate (AC-17); not an assertion."""
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / f"{name}.png"))


@pytest.fixture
async def page(browser, office) -> AsyncIterator[Page]:  # noqa: F811  (the browser fixture)
    opened = await open_page(browser, office)
    await expect(opened.locator("[data-ticket-models]")).to_be_visible()
    yield opened
    await opened.close()


async def test_ac1_model_sheet_saves_provider_model_for_ticket_and_plan(page, office) -> None:
    await page.click("[data-ticket-models]")
    await page.select_option('[data-tm-model=""]', DEEPSEEK)
    loads = office.setup_loads
    await page.click('[data-save-ticket-model][data-stage=""]')
    await drawn_again(page, office, loads)
    await page.select_option('[data-tm-model="plan"]', DEEPSEEK)
    await shot(page, "ac1-model-sheet")
    await page.click('[data-save-ticket-model][data-stage="plan"]')

    await expect(page.locator(".toast").last).to_have_text("Đã lưu; áp dụng từ lượt sau của ticket")
    assert office.posted == [(f"/api/tickets/{KEY}/models", {"stage": None, "model": DEEPSEEK, "effort": ""}),
                             (f"/api/tickets/{KEY}/models", {"stage": "plan", "model": DEEPSEEK, "effort": ""})]


async def test_ac2_picker_panel_groups_models_under_provider_and_kind(page) -> None:
    await page.click("[data-ticket-models]")
    await page.click('tr:has([data-tm-model=""]) [data-model-browse]')
    await shot(page, "ac2-picker")

    await expect(page.locator(".model-group h4")).to_have_text(["Anthropic · CLI", "Kiro · CLI", "openrouter · API", "ollama · local", "mistral · API"])


async def test_ac3_typing_deep_leaves_only_deepseek(page) -> None:
    await page.click("[data-ticket-models]")
    await page.click('tr:has([data-tm-model=""]) [data-model-browse]')
    await page.fill("[data-model-q]", "deep")
    await shot(page, "ac3-search")

    await expect(page.locator("[data-model-pick]")).to_have_count(1)


async def test_ac3_picking_a_model_in_the_panel_sets_the_row(page) -> None:
    await page.click("[data-ticket-models]")
    await page.click('tr:has([data-tm-model="plan"]) [data-model-browse]')
    await page.click(f'[data-model-pick="{DEEPSEEK}"]')

    await expect(page.locator('[data-tm-model="plan"]')).to_have_value(DEEPSEEK)


async def test_ac4_provider_without_key_is_dimmed_and_ket_noi_opens_it(page) -> None:
    await page.click("[data-ticket-models]")
    await page.click('tr:has([data-tm-model=""]) [data-model-browse]')
    row = page.locator(".model-row", has=page.locator('[data-model-pick="mistral:mistral-large"]'))
    await expect(row).to_contain_text("thiếu key")
    await row.scroll_into_view_if_needed()
    await shot(page, "ac4-missing-key")
    await row.locator("[data-model-connect]").click()

    await expect(page.locator('details[data-conn-id="mistral"]')).to_have_attribute("open", "")


async def open_provider(page: Page, connection_id: str = "openrouter") -> None:
    await page.click('[data-page="connections"]')
    await page.click('[data-conn-open="openai_compatible"]')
    await page.locator(f'details[data-conn-id="{connection_id}"] > summary').click()


async def test_ac6_provider_shows_its_models_and_a_fetch_button(page) -> None:
    await open_provider(page)
    await shot(page, "ac6-connections")

    await expect(page.locator('details[data-conn-id="openrouter"] .provider-models')).to_contain_text("2 model")


async def test_ac6_adding_a_provider_saves_its_name_base_url_and_key_then_checks_it(page, office) -> None:
    await page.click('[data-page="connections"]')
    await page.click('[data-conn-add="openai_compatible"]')
    form = page.locator(".conn.add [data-conn-form]")
    await form.locator('[data-c="id"]').fill("deepseek")
    await form.locator('[data-cfg="base_url"]').fill("https://api.deepseek.com/v1")
    await form.locator('[data-sec="api_key"]').fill("sk-test-AO72")
    await form.locator("[data-conn-save]").click()

    await expect(page.locator(".toast").last).to_have_text("Đã lưu deepseek: hoạt động — 2 model")
    saved = [body for url, body in office.posted if url == "/api/connections"]
    assert [(b["id"], b["use"], b["config"], b["secret"]) for b in saved] == [("deepseek", "openai_compatible", {"base_url": "https://api.deepseek.com/v1"}, {"api_key": "sk-test-AO72"})]


async def test_ac6_check_connection_shows_the_result(page, office) -> None:
    await open_provider(page)
    await page.locator('details[data-conn-id="openrouter"] [data-conn-form] [data-conn-test]').click()

    await expect(page.locator(".toast").last).to_have_text("openrouter: hoạt động — 2 model")


async def test_ac6_fetch_models_asks_the_provider_again(page, office) -> None:
    await open_provider(page)
    await page.locator('details[data-conn-id="openrouter"] .provider-models [data-conn-test]').click()

    await expect(page.locator(".toast").last).to_have_text("openrouter: hoạt động — 2 model")
    assert office.posted == [("/api/connections/openrouter/test", None)]


async def test_ac6_editing_a_provider_saves_it_under_the_same_id(page, office) -> None:
    await open_provider(page)
    form = page.locator('details[data-conn-id="openrouter"] [data-conn-form]')
    await form.locator('[data-c="description"]').fill("Model rẻ cho bước Làm")
    await form.locator("[data-conn-save]").click()

    await expect(page.locator(".toast").last).to_contain_text("Đã lưu openrouter")
    saved = [body for url, body in office.posted if url == "/api/connections"]
    assert [(b["id"], b["description"]) for b in saved] == [("openrouter", "Model rẻ cho bước Làm")]


async def test_ac6_removing_a_provider_deletes_it(page, office) -> None:
    page.on("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))
    await open_provider(page)
    await page.locator('details[data-conn-id="openrouter"] [data-conn-remove]').click()

    async with asyncio.timeout(5):
        while not office.posted:
            await asyncio.sleep(0.02)
    assert office.posted == [("DELETE /api/connections/openrouter", None)]


async def test_ac7_settings_ai_link_opens_the_model_ai_group(page) -> None:
    await page.click('[data-page="setup"]')
    await expect(page.locator("[data-model-providers]")).to_be_visible()
    await shot(page, "ac7-settings-ai")
    await page.click("[data-model-providers]")

    await expect(page.locator('[data-conn-group="models"] + .conn-detail .conn-detail-head')).to_contain_text("Nhà cung cấp model")


async def test_ac8_header_of_an_unmeasured_stage_says_not_measured(page) -> None:
    await expect(page.locator(".pane-meta")).to_contain_text("stage không đo được · ticket không đo được")


async def test_ac11_empty_board_says_so(browser, office) -> None:  # noqa: F811
    office.tickets = []
    page = await open_page(browser, office, focus=None)

    await expect(page.locator("#sidebar .empty").first).to_have_text("Chưa có việc. Bấm + để giao việc cho AI.")


async def test_ac11_board_error_offers_retry_that_loads_it(browser, office) -> None:  # noqa: F811
    office.fail.add("/api/board")
    page = await open_page(browser, office, focus=None)
    await expect(page.locator("#sidebar .state-error")).to_contain_text("office không trả lời")
    office.fail.clear()
    await page.click('[data-retry="board"]')

    await expect(page.locator("#sidebar .tk")).to_have_count(1)


async def test_ac11_ticket_pane_error_offers_retry_that_loads_it(browser, office) -> None:  # noqa: F811
    office.fail.add(f"/api/tickets/{KEY}")
    page = await open_page(browser, office)
    await expect(page.locator(".pane .state-error")).to_contain_text("office không trả lời")
    await shot(page, "ac11-pane-error")
    office.fail.clear()
    await page.click(f'[data-retry-ticket="{KEY}"]')

    await expect(page.locator("[data-ticket-models]")).to_be_visible()


@pytest.mark.parametrize(("page_name", "path", "loaded"), [("connections", "/api/connections", "[data-conn-group]"), ("metrics", "/api/metrics", "[data-metrics]")])
async def test_ac11_sheet_error_offers_retry_that_loads_it(browser, office, page_name, path, loaded) -> None:  # noqa: F811
    office.fail.add(path)
    page = await open_page(browser, office, focus=None)
    await page.click(f'[data-page="{page_name}"]')
    await expect(page.locator("#overlay .state-error")).to_contain_text("office không trả lời")
    office.fail.clear()
    await page.click('[data-retry="sheet"]')

    await expect(page.locator(loaded).first).to_be_visible()


async def test_ac12_slash_goes_to_the_ticket_search(page) -> None:
    await page.keyboard.press("/")

    await expect(page.locator("[data-side-q]")).to_be_focused()


async def test_ac12_n_opens_the_new_task_form(page) -> None:
    await page.keyboard.press("n")

    await expect(page.locator(".sheet-head h2")).to_have_text("Giao việc mới cho AI")


async def test_ac12_question_mark_opens_the_shortcuts(page) -> None:
    await page.keyboard.press("?")

    await expect(page.locator(".sheet-head h2")).to_have_text("Phím tắt")


async def test_ac12_the_keys_type_in_the_steer_box(page) -> None:
    await page.click("[data-steer]")
    await page.keyboard.type("/n?")

    await expect(page.locator("[data-steer]")).to_have_value("/n?")


async def test_ac12_escape_still_closes_a_sheet(page) -> None:
    await page.keyboard.press("?")
    await page.keyboard.press("Escape")

    await expect(page.locator("#overlay")).to_be_hidden()


async def test_ac16_enter_in_the_steer_box_still_sends_the_steer(page, office) -> None:
    await page.fill("[data-steer]", "Giữ nguyên luồng merge")
    await page.press("[data-steer]", "Enter")

    async with asyncio.timeout(5):
        while not office.posted:
            await asyncio.sleep(0.02)
    assert office.posted == [(f"/api/tickets/{KEY}/control", {"cmd": "steer", "text": "Giữ nguyên luồng merge"})]


async def test_ac13_tab_focus_draws_a_ring(page) -> None:
    await page.keyboard.press("Tab")
    outline = await page.evaluate("() => getComputedStyle(document.activeElement).outlineStyle")

    assert outline == "solid"


@pytest.mark.parametrize("width", [768, 1280])
async def test_ac14_board_and_pane_do_not_scroll_sideways(browser, office, width) -> None:  # noqa: F811
    page = await open_page(browser, office, width=width)
    await expect(page.locator("[data-ticket-models]")).to_be_visible()
    await shot(page, f"ac14-board-{width}")
    overflow = await page.evaluate("() => [document.documentElement, ...document.querySelectorAll('#panes, .pane')].filter((el) => el.scrollWidth > el.clientWidth).map((el) => el.id || el.className)")

    assert overflow == []
