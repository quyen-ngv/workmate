"""AO-39 AC-10: the switch "Tạo ticket khi CI nhánh chính đỏ" in the project settings, in a real browser. Every request of
the page goes to a real office (the `web` fixture's TestClient), so saving and reloading read what the office stored."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from playwright.async_api import Browser, Page, Route, WebSocketRoute, async_playwright, expect

from .test_docweb import web  # noqa: F401  (fixture)

BASE = "http://localhost:8765"
CHANNELS = ("chrome", "msedge")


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


async def open_settings(browser: Browser, client) -> Page:
    """The team page with every request answered by the office behind `client`; the settings sheet open. Requests are
    passed one at a time: the TestClient is one client, not a server taking requests side by side."""
    one_at_a_time = asyncio.Lock()

    async def forward(route: Route) -> None:
        request = route.request
        async with one_at_a_time:
            answer = await asyncio.to_thread(
                client.request, request.method, request.url[len(BASE) :], content=request.post_data_buffer, headers=dict(request.headers), follow_redirects=False
            )
        await route.fulfill(status=answer.status_code, body=answer.content, headers={"content-type": answer.headers.get("content-type", "application/json")})

    def no_live_events(_ws: WebSocketRoute) -> None:
        return None

    page = await browser.new_page(viewport={"width": 1280, "height": 900})
    await page.route(f"{BASE}/**", forward)
    await page.route_web_socket("**/api/ws", no_live_events)
    await page.goto(f"{BASE}/team")
    await page.locator('[data-page="setup"]').click()
    return page


def switch(page: Page, project_id: str):
    return page.locator(f'[data-proj="{project_id}"] [data-pf-ci-tickets]')


async def save_and_reload(page: Page, project_id: str) -> None:
    await page.locator(f'[data-save-project="{project_id}"]').click()
    await expect(page.locator(".toast").last).to_contain_text("Đã lưu")
    await page.reload()
    await page.locator('[data-page="setup"]').click()


async def test_ao39_ac10_switch_turned_on_and_saved_stays_on_after_reload(browser, web) -> None:  # noqa: F811
    _office, c, _team, _people, project = web
    page = await open_settings(browser, c)

    await switch(page, project.id).check()
    await save_and_reload(page, project.id)

    await expect(switch(page, project.id)).to_be_checked()


async def test_ao39_ac10_switch_turned_off_and_saved_stays_off_after_reload(browser, web) -> None:  # noqa: F811
    _office, c, _team, _people, project = web
    c.portal.call(lambda: _office.projects.configure(project.id, ci_tickets=True))
    page = await open_settings(browser, c)

    await switch(page, project.id).uncheck()
    await save_and_reload(page, project.id)

    await expect(switch(page, project.id)).not_to_be_checked()
