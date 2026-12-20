"""The start chat of the team UI: the office AI turns what people write into ticket proposals and points them to the
page where something must be set up."""

from __future__ import annotations

import contextlib
import re
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from minions.adapters import registry
from minions.app import Office
from minions.config import Settings
from minions.domain.run import TurnResult, TurnStatus
from minions.domain.work import InteractionKind
from minions.engine import context
from minions.ports.connection import Capability, ConnectionSpec, ConnectorError, Health, Scope
from minions.ports.docs import DocContent, DocRef
from minions.web.server import create_app

from .fakes import FakeRuntime, TurnCtx
from .seed import seed_db
from .test_web import HEADERS, TOKEN, login


@pytest.fixture
def client(tmp_path):
    runtime = FakeRuntime(scripts=[])
    office = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False, doc_sweep_s=0), runtime=runtime)
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()  # on the client's event loop
        await office.start_notifier()
        yield
        await office.close()

    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="http://localhost:8765") as c:
        login(c)
        yield office, runtime, c


def test_a_request_in_the_start_chat_becomes_a_proposal_and_a_button(client) -> None:
    office, runtime, c = client

    async def ai(ctx: TurnCtx) -> TurnResult:
        assert "# Start chat (team UI)" in ctx.spec.system_prompt, "the office AI's direct chat follows the start-chat rules"
        await ctx.office("suggest_actions", {"text": "Chưa có kết nối Jira: thêm ở trang Kết nối.", "actions": [{"page": "connections"}]})
        await ctx.office("propose_tickets", {"items": [
            {"title": "Hạn mức hoàn tiền theo loại khách", "why": "BA yêu cầu trong chat", "description": "AC-1: khách VIP 20 lần/ngày", "workflow": "epic"},
        ]})
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s1", text="Tôi đã đề xuất 1 epic, bạn xem và duyệt nhé.")

    runtime.scripts.append(ai)
    start = c.get("/api/copilot", headers=HEADERS).json()
    assert start["messages"] == [] and start["ai"]["name"] == office.settings.ai_name
    conv = start["conversation"]["id"]
    assert c.get("/api/copilot", headers=HEADERS).json()["conversation"]["id"] == conv, "one start chat, created once"
    c.post(f"/api/conversations/{conv}/messages", json={"body": "Cần thêm hạn mức hoàn tiền theo loại khách"}, headers=HEADERS)
    c.portal.call(lambda: office.scheduler.wait_idle(timeout=15))
    after = c.get("/api/copilot", headers=HEADERS).json()

    bodies = [(m["author_kind"], m["body"], m["meta"].get("actions")) for m in after["messages"]]
    assert bodies[0][:2] == ("user", "Cần thêm hạn mức hoàn tiền theo loại khách")
    assert ("actor", "Chưa có kết nối Jira: thêm ở trang Kết nối.", [{"page": "connections", "label": "kết nối Jira, Confluence, Bitbucket, MCP… (Kết nối)"}]) in bodies
    assert bodies[-1][:2] == ("actor", "Tôi đã đề xuất 1 epic, bạn xem và duyệt nhé.")
    (card,) = after["pending"]
    assert card["kind"] == InteractionKind.PROPOSE_TICKETS.value and card["payload"]["items"][0]["workflow"] == "epic" and not after["thinking"]


def test_the_start_chat_rules_are_only_for_the_office_ais_direct_chat() -> None:
    assert context.COPILOT_CHAT_RULES_BLOCK.startswith("\n\n# Start chat (team UI)")
    assert "propose_tickets" in context.COPILOT_CHAT_RULES and "suggest_actions" in context.COPILOT_CHAT_RULES


class NoConfig(BaseModel):
    pass


class JiraLike:
    """A tracker that reads issues as documents, like Jira Cloud: browse URLs are recognised, bare keys only by
    `projects` (none listed here)."""

    name: ClassVar[str] = "jira_like"
    title: ClassVar[str] = "Jira giả"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.DOCS, Capability.TRACKER})
    config_schema: ClassVar[type[BaseModel]] = NoConfig
    secret_fields: ClassVar[tuple[str, ...]] = ()

    def __init__(self, config: Any, secret: dict[str, str], **_: Any) -> None:
        pass

    async def test(self) -> Health:
        return Health(state="ok")

    async def close(self) -> None:
        return None

    def recognize(self, text: str) -> list[DocRef]:
        return [DocRef(ref=m.group(1), kind="jira_like") for m in re.finditer(r"https://jira\.test/browse/([A-Z]+-\d+)", text)]

    def in_scope(self, ref: DocRef, scope: Scope) -> bool:
        return True

    async def fetch(self, ref: DocRef, scope: Scope) -> DocContent:
        if ref.ref != "HFTNP-2481":
            raise ConnectorError("not_found", f"không có {ref.ref}")
        return DocContent(title="HFTNP-2481: Đổi Side sang BUY/SELL", text="Mô tả chi tiết của ticket.", version="3", url="https://jira.test/browse/HFTNP-2481")

    async def search(self, query: str, scope: Any = None, limit: int = 10) -> list[Any]:
        return []


def test_the_start_chat_reads_a_jira_issue_through_the_teams_connection(client) -> None:
    office, runtime, c = client
    registry.register("jira_like", JiraLike)
    try:
        async def prepare():
            team = await office.teams.create_team("Pay")  # THE team; Jira was connected for it, not office-wide
            await office.connections.save(ConnectionSpec(id="jira", use="jira_like", scope=f"team:{team.id}"))

        c.portal.call(prepare)
        seen: dict[str, str] = {}

        async def ai(ctx: TurnCtx) -> TurnResult:
            tools = {t.name for t in ctx.spec.internal_tools}
            assert {"source_get", "source_search", "jira_issue", "jira_search"} <= tools and "jira_comment" not in tools, tools
            seen["url"] = await ctx.office("source_get", {"ref": "https://jira.test/browse/HFTNP-2481"})
            seen["key"] = await ctx.office("source_get", {"ref": "HFTNP-2481"})  # a bare key, no projects listed
            return TurnResult(status=TurnStatus.COMPLETED, session_id="s1", text="Đã đọc HFTNP-2481.")

        runtime.scripts.append(ai)
        conv = c.get("/api/copilot", headers=HEADERS).json()["conversation"]["id"]
        c.post(f"/api/conversations/{conv}/messages", json={"body": "làm rõ https://jira.test/browse/HFTNP-2481"}, headers=HEADERS)
        c.portal.call(lambda: office.scheduler.wait_idle(timeout=15))
        for page in (seen["url"], seen["key"]):
            assert page.startswith("# HFTNP-2481: Đổi Side sang BUY/SELL") and "Mô tả chi tiết của ticket." in page, page
    finally:
        registry.unregister("jira_like")



def test_the_chat_answer_streams_over_the_bus_and_its_pieces_are_not_stored(client) -> None:
    office, runtime, c = client
    conv = c.get("/api/copilot", headers=HEADERS).json()["conversation"]["id"]
    specs: list[Any] = []

    async def ai(ctx: TurnCtx) -> TurnResult:
        specs.append(ctx.spec)
        for piece in ("Xin ", "chào ", "bạn"):
            await ctx.sink("text_delta", {"text": piece})
        await ctx.sink("text", {"text": "Xin chào bạn", "subagent": False})
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s1", text="Xin chào bạn")

    runtime.scripts.append(ai)

    seen: list[dict[str, Any]] = []
    publish = office.bus.publish

    def recording(name: str, /, **data: Any) -> None:
        if name == "chat.delta":
            seen.append(data)
        publish(name, **data)

    office.bus.publish = recording  # type: ignore[method-assign]
    c.post(f"/api/conversations/{conv}/messages", json={"body": "chào"}, headers=HEADERS)
    c.portal.call(lambda: office.scheduler.wait_idle(timeout=15))

    assert [d["text"] for d in seen] == ["Xin ", "chào ", "bạn"] and {d["conversation_id"] for d in seen} == {conv}
    (spec,) = specs
    assert spec.live_key and f":c{conv}" in spec.live_key, "the chat runs on its live process"
    assert "What you remember" not in spec.system_prompt, "a fixed system prompt keeps the live process across messages"
    kinds = {r["kind"] for r in c.portal.call(lambda: office.db.fetchall("SELECT kind FROM run_events"))}
    assert "text" in kinds and "text_delta" not in kinds, "pieces of the answer are live only; the full text is logged"
    assert c.get("/api/copilot", headers=HEADERS).json()["messages"][-1]["body"] == "Xin chào bạn"


def test_a_resumed_chat_is_told_each_memory_once(client) -> None:
    """Memories ride along with a chat message (the system prompt stays fixed), but only the first time: the session's
    transcript already holds them, so repeating them on every message would only fill the context."""
    office, runtime, c = client
    conv = c.get("/api/copilot", headers=HEADERS).json()["conversation"]["id"]
    actor = c.portal.call(lambda: office.org.find_actor(office.settings.ai_name))
    memory = c.portal.call(lambda: office.memory.add(actor, "Lan thích báo cáo ngắn", created_by="Lan"))
    prompts: list[str] = []

    async def ai(ctx: TurnCtx) -> TurnResult:
        prompts.append(ctx.spec.prompt)
        return TurnResult(status=TurnStatus.COMPLETED, session_id="s-mem", text="ok")

    def say(body: str) -> None:
        runtime.scripts.append(ai)
        c.post(f"/api/conversations/{conv}/messages", json={"body": body}, headers=HEADERS)
        c.portal.call(lambda: office.scheduler.wait_idle(timeout=15))

    say("Lan muốn báo cáo thế nào?")
    say("Còn báo cáo tuần thì sao?")
    assert "Lan thích báo cáo ngắn" in prompts[0]
    assert "Lan thích báo cáo ngắn" not in prompts[1], "the resumed session already holds that memory"
    c.portal.call(lambda: office.memory.update(memory.id, content="Lan thích báo cáo ngắn, có bảng"))
    say("Báo cáo tháng?")
    assert "Lan thích báo cáo ngắn, có bảng" in prompts[2], "an edited memory is told again"
