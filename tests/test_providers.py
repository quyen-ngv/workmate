"""AO-69: model providers over the OpenAI API, through the whole office. A real Office (temporary database) runs tickets
and chats with the real OpenAI compatible runtime and the real gate and policy; the provider is an httpx.MockTransport.
Claude and Kiro are scripted fakes: a run on them would show as a turn of theirs."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from minions.app import Office
from minions.config import Settings
from minions.domain.run import RunStatus, split_model
from minions.domain.work import Ticket
from minions.ports.connection import ConnectionSpec, ConnectorError
from minions.runtimes.openai_compat import OpenAICompatRuntime
from minions.runtimes.router import RuntimeRouter
from minions.runtimes.session_store import DbSessionStore
from minions.security.policy import OFFICE_DATA_HINT
from minions.services.preflight import Preflight
from minions.web.server import create_app

from .fakes import FakeRuntime
from .seed import install_positions, seed_db

CLOUD = "https://openrouter.example/api/v1"
LOCAL = "http://localhost:11434/v1"
TEST_KEY = "sk-test-AO69"
MODEL = "deepseek/deepseek-chat"
PRICED = {MODEL: {"input_price": 3.0, "output_price": 15.0}}
OFFICE_MODEL = "claude-sonnet-5-5"
TOKEN = "t" * 40
HEADERS = {"X-Requested-With": "minions"}


def tool_call(name: str, args: dict[str, Any], usage: dict[str, int] | None = None) -> dict[str, Any]:
    call = {"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    reply: dict[str, Any] = {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [call]}}]}
    if usage is not None:
        reply["usage"] = usage
    return reply


def answer(usage: dict[str, int] | None = None) -> dict[str, Any]:
    reply: dict[str, Any] = {"choices": [{"message": {"role": "assistant", "content": "Đã xong phần việc của bước này."}}]}
    if usage is not None:
        reply["usage"] = usage
    return reply


class FakeApi:
    """The provider: GET /models lists `models` (or answers `models_status`), POST /chat/completions answers `replies` in
    order (then a plain answer), or `chat_status` with an error body that echoes the request's Authorization header."""

    def __init__(self) -> None:
        self.models = [MODEL, "qwen/qwen-2.5-coder"]
        self.models_status = 200
        self.chat_status = 200
        self.failure: Exception | None = None
        self.replies: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        if request.url.path.endswith("/models"):
            if self.models_status != 200:
                return httpx.Response(self.models_status)
            return httpx.Response(200, json={"data": [{"id": m} for m in self.models]})
        if self.chat_status != 200:
            return httpx.Response(self.chat_status, json={"error": f"upstream failed for {request.headers.get('authorization')}"})
        return httpx.Response(200, json=self.replies.pop(0) if self.replies else answer({"prompt_tokens": 500, "completion_tokens": 20}))

    def chats(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/chat/completions")]

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.chats()]


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def claude() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, api, claude) -> AsyncIterator[Office]:
    settings = Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, corrective_turns=0, transient_retry_delays_s=[0, 0, 0], ai_model=OFFICE_MODEL)
    o = Office(settings, runtime=claude)
    o.providers.transport = httpx.MockTransport(api)
    o.runtime = RuntimeRouter(claude, FakeRuntime(scripts=[]), OpenAICompatRuntime(o.providers.resolve, DbSessionStore(o.db)), is_provider=o.providers.is_provider)
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    await o.start_notifier()
    yield o
    await o.close()


@pytest.fixture
async def client(office) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(office, TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8765", headers=HEADERS) as c:
        await c.get(f"/login?t={TOKEN}")
        yield c


async def connect(office: Office, connection_id: str = "openrouter", *, base_url: str = CLOUD, models: dict | None = None, api_key: str = TEST_KEY) -> None:
    config = {"base_url": base_url, "models": PRICED if models is None else models}
    await office.connections.save(ConnectionSpec(id=connection_id, use="openai_compatible", config=config), secret={"api_key": api_key} if api_key else None)


async def run_ticket(office: Office, model: str) -> Ticket:
    """A code-workflow ticket chosen to run on `model`; returns it once its first run is over."""
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="Thêm nút xuất CSV ở trang hoá đơn")
    await office.tickets.set_models(ticket.id, {"model": model})
    await office.stages.start(ticket.key, template="code", by="Lan")
    await office.scheduler.wait_idle(timeout=60)
    return await office.tickets.get(ticket.id)


async def only_run(office: Office, ticket: Ticket) -> Any:
    [run] = await office.runs.for_ticket(ticket.id)
    return run


async def audit(office: Office, action: str) -> list[str]:
    rows = await office.db.fetchall("SELECT outcome FROM audit_log WHERE action = ? ORDER BY ts", (action,))
    return [r["outcome"] for r in rows]


async def everything_stored(office: Office) -> str:
    """What the office kept of the runs: transcripts, events, errors."""
    parts = [r["entry_json"] for r in await office.db.fetchall("SELECT entry_json FROM session_entries")]
    parts += [r["payload_json"] or "" for r in await office.db.fetchall("SELECT payload_json FROM run_events")]
    parts += [r["error"] or "" for r in await office.db.fetchall("SELECT error FROM runs")]
    parts += [c.body for t in await office.tickets.list(limit=50) for c in await office.tickets.comments(t.id, limit=100)]
    return "\n".join(parts)


def tool_results(body: dict[str, Any]) -> list[str]:
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


# ---- AC-1: one stage with a tool call, through the office gate, with usage and cost ---------------------------------


async def test_ac1_ticket_stage_write_goes_through_office_gate(office: Office, api: FakeApi) -> None:
    await connect(office)
    api.replies = [tool_call("Write", {"file_path": "notes.md", "content": "AO-69"}, {"prompt_tokens": 1000, "completion_tokens": 100}), answer({"prompt_tokens": 1200, "completion_tokens": 300})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert await audit(office, "tool:Write") == ["allowed"]


async def test_ac1_ticket_run_records_usage_and_cost_of_the_answers(office: Office, api: FakeApi) -> None:
    await connect(office)
    api.replies = [tool_call("Write", {"file_path": "notes.md", "content": "AO-69"}, {"prompt_tokens": 1000, "completion_tokens": 100}), answer({"prompt_tokens": 1200, "completion_tokens": 300})]

    run = await only_run(office, await run_ticket(office, f"openrouter:{MODEL}"))

    assert (run.usage.input_tokens, run.usage.output_tokens, run.cost_usd) == (2200, 400, 0.0126)


# ---- AC-2: a local server without key or price ----------------------------------------------------------------------


async def test_ac2_local_provider_run_costs_zero_and_sends_no_key(office: Office, api: FakeApi) -> None:
    await connect(office, "ollama", base_url=LOCAL, models={}, api_key="")
    api.replies = [answer({"prompt_tokens": 900, "completion_tokens": 40})]

    run = await only_run(office, await run_ticket(office, "ollama:qwen2.5-coder:32b"))

    assert (run.cost_usd, run.usage.cost_unmeasured, "authorization" in api.chats()[0].headers) == (0.0, False, False)


# ---- AC-3: Claude and Kiro run as before, also with a provider connected ------------------------------------------


@pytest.mark.parametrize(("model", "runtime"), [(OFFICE_MODEL, "claude"), ("kiro:claude-sonnet-4.5", "kiro")])
async def test_ac3_claude_or_kiro_ticket_runs_on_its_runtime_with_provider_connected(office: Office, api: FakeApi, model: str, runtime: str) -> None:
    await connect(office)

    await run_ticket(office, model)

    assert ([s.model for s in getattr(office.runtime, runtime).specs], api.chats()) == ([model], [])


# ---- AC-4 and CD-1: the API key lives in the secret file and in the request header only ------------------------------


async def test_ac4_saved_key_is_in_secret_file_and_not_in_connections_api(office: Office, client: httpx.AsyncClient) -> None:
    body = {"id": "openrouter", "use": "openai_compatible", "scope": "office", "config": {"base_url": CLOUD, "models": PRICED}, "secret": {"api_key": TEST_KEY}}

    saved = await client.post("/api/connections", json=body)
    listed = await client.get("/api/connections")

    secret_file = office.settings.data_dir / "secrets" / "openrouter.json"
    assert (json.loads(secret_file.read_text(encoding="utf-8")), TEST_KEY in saved.text, TEST_KEY in listed.text) == ({"api_key": TEST_KEY}, False, False)


async def test_ac4_provider_error_echoing_the_key_leaves_no_trace_of_it(office: Office, api: FakeApi, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    await connect(office)
    api.chat_status = 500

    await run_ticket(office, f"openrouter:{MODEL}")

    assert (len(api.chats()) > 0, TEST_KEY in await everything_stored(office), TEST_KEY in caplog.text) == (True, False, False)


async def test_cd1_key_only_in_request_header_never_in_prompt_history_events_or_log(office: Office, api: FakeApi, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    await connect(office)
    api.replies = [tool_call("Bash", {"command": "echo xin chao"}), answer({"prompt_tokens": 800, "completion_tokens": 30})]

    await run_ticket(office, f"openrouter:{MODEL}")

    sent = "\n".join(r.content.decode() for r in api.chats())
    headers = {r.headers["authorization"] for r in api.chats()}
    assert (headers, TEST_KEY in sent, TEST_KEY in await everything_stored(office), TEST_KEY in caplog.text) == ({f"Bearer {TEST_KEY}"}, False, False, False)


async def test_cd1_key_is_read_from_secret_file_when_the_run_calls(office: Office, api: FakeApi) -> None:
    await connect(office)
    (office.settings.data_dir / "secrets" / "openrouter.json").write_text(json.dumps({"api_key": "sk-test-AO69-rotated"}), encoding="utf-8")

    await run_ticket(office, f"openrouter:{MODEL}")

    assert api.chats()[0].headers["authorization"] == "Bearer sk-test-AO69-rotated"


async def test_cd1_bash_reading_the_secrets_folder_is_denied_by_policy(office: Office, api: FakeApi) -> None:
    await connect(office)
    secret_file = office.settings.data_dir / "secrets" / "openrouter.json"
    api.replies = [tool_call("Bash", {"command": f'cat "{secret_file}"'}), answer({"prompt_tokens": 800, "completion_tokens": 30})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert (tool_results(api.bodies()[1]), await audit(office, "tool:Bash")) == ([f"command touches a protected location. {OFFICE_DATA_HINT}"], ["denied"])


async def test_cd1_read_of_the_secret_file_is_denied_by_policy(office: Office, api: FakeApi) -> None:
    await connect(office)
    secret_file = office.settings.data_dir / "secrets" / "openrouter.json"
    api.replies = [tool_call("Read", {"file_path": str(secret_file)}), answer({"prompt_tokens": 800, "completion_tokens": 30})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert tool_results(api.bodies()[1]) == [f"{secret_file.resolve()} is a protected location. {OFFICE_DATA_HINT}"]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
async def test_cd1_change_outside_the_ticket_workspace_is_denied_by_policy(office: Office, api: FakeApi, tmp_path, tool: str) -> None:
    await connect(office)
    outside = tmp_path / "outside.md"
    outside.write_text("giữ nguyên", encoding="utf-8")
    args = {"file_path": str(outside), "content": "ghi đè"} if tool == "Write" else {"file_path": str(outside), "old_string": "giữ nguyên", "new_string": "ghi đè"}
    api.replies = [tool_call(tool, args), answer({"prompt_tokens": 800, "completion_tokens": 30})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert (outside.read_text(encoding="utf-8"), tool_results(api.bodies()[1]), await audit(office, f"tool:{tool}")) == (
        "giữ nguyên", [f"{outside.resolve()} is outside this ticket's workspace"], ["denied"]
    )


# ---- AC-5: the model's prefix picks the runtime ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "runtime", "name"),
    [
        ("openrouter:deepseek/deepseek-chat", "provider", "deepseek/deepseek-chat"),
        ("ollama:qwen2.5-coder:32b", "provider", "qwen2.5-coder:32b"),
        ("kiro:x", "kiro", "x"),
        ("claude-opus-5-5", "claude", "claude-opus-5-5"),
        ("foo:bar", "claude", "bar"),
    ],
)
async def test_ac5_router_picks_runtime_by_provider_prefix(office: Office, model: str, runtime: str, name: str) -> None:
    await connect(office)
    await connect(office, "ollama", base_url=LOCAL, models={}, api_key="")

    picked = office.runtime.pick(model)

    assert (picked is getattr(office.runtime, runtime), split_model(model)[1] if ":" in model else model) == (True, name)


@pytest.mark.parametrize("connection_id", ["kiro", "claude"])
async def test_ac5_provider_connection_cannot_take_a_runtime_name(office: Office, connection_id: str) -> None:
    with pytest.raises(ConnectorError, match="đã là tên runtime"):
        await connect(office, connection_id)


# ---- AC-6: a stage's model through the API runs on the provider --------------------------------------------------


async def test_ac6_build_stage_model_set_through_api_calls_that_provider(office: Office, api: FakeApi, client: httpx.AsyncClient) -> None:
    await connect(office)
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="Thêm nút xuất CSV ở trang hoá đơn")
    await office.stages.start(ticket.key, template="code", by="Lan")
    await office.scheduler.wait_idle(timeout=60)
    await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": "build", "model": "openrouter:x"})

    for _ in range(2):
        await office.stages.advance(ticket.id, by="Lan")
        await office.scheduler.wait_idle(timeout=60)

    assert [(str(r.url), json.loads(r.content)["model"]) for r in api.chats()] == [(f"{CLOUD}/chat/completions", "x")]


async def test_ac6_disabled_provider_fails_the_run_and_never_falls_back_to_claude(office: Office, claude: FakeRuntime) -> None:
    await connect(office)
    spec = await office.connections.get("openrouter")
    await office.connections.save(spec.model_copy(update={"enabled": False}))

    run = await only_run(office, await run_ticket(office, f"openrouter:{MODEL}"))

    assert (run.status, "đang tắt" in (run.error or ""), claude.specs) == (RunStatus.FAILED, True, [])


# ---- AC-7: refreshing the models keeps the ones a person added --------------------------------------------------


async def test_ac7_refresh_adds_listed_models_to_the_one_added_by_hand(office: Office) -> None:
    await connect(office, models={"my/manual-model": {"input_price": 1.0, "output_price": 2.0}})

    await office.connections.health("openrouter")

    spec = await office.connections.get("openrouter")
    assert sorted(spec.config["models"]) == ["deepseek/deepseek-chat", "my/manual-model", "qwen/qwen-2.5-coder"]


async def test_ac7_listed_model_already_added_keeps_what_the_person_said(office: Office, api: FakeApi) -> None:
    api.models = [MODEL]
    await connect(office, models={MODEL: {"input_price": 0.27, "output_price": 1.1, "context_window": 64000}})

    await office.connections.health("openrouter")

    spec = await office.connections.get("openrouter")
    assert spec.config["models"] == {MODEL: {"input_price": 0.27, "output_price": 1.1, "context_window": 64000}}


# ---- AC-8: a provider without usage is shown as not measured ----------------------------------------------------


async def test_ac8_run_without_usage_counts_as_unmeasured_in_summary(office: Office, api: FakeApi) -> None:
    await connect(office)
    api.replies = [answer(None)]

    ticket = await run_ticket(office, f"openrouter:{MODEL}")

    summary = await office.runs.usage_summary(ticket_ids=[ticket.id])
    assert (summary["unmeasured_runs"], (await only_run(office, ticket)).usage.unmeasured) == (1, True)


async def test_ac8_measured_run_is_not_counted_as_unmeasured(office: Office, api: FakeApi) -> None:
    await connect(office)
    api.replies = [answer({"prompt_tokens": 800, "completion_tokens": 30})]

    ticket = await run_ticket(office, f"openrouter:{MODEL}")

    assert (await office.runs.usage_summary(ticket_ids=[ticket.id]))["unmeasured_runs"] == 0


# ---- AC-9 / AC-10: the provider's key and road are checked before a run ------------------------------------------


async def test_ac9_refused_key_starts_no_run_and_waits_naming_the_connection(office: Office, api: FakeApi) -> None:
    office.preflight = Preflight(office)
    await connect(office)
    api.models_status = 401

    ticket = await run_ticket(office, f"openrouter:{MODEL}")

    comments = "\n".join(c.body for c in await office.tickets.comments(ticket.id, limit=50))
    waits = [w.payload["sign_in"]["runtime"] for w in await office.wakes.sign_in_waits()]
    assert (await office.runs.for_ticket(ticket.id), api.chats(), waits, "kết nối `openrouter`" in comments) == ([], [], ["openrouter"], True)


async def test_ac9_key_accepted_again_releases_the_wait_and_runs(office: Office, api: FakeApi) -> None:
    office.preflight = Preflight(office)
    await connect(office)
    api.models_status = 401
    ticket = await run_ticket(office, f"openrouter:{MODEL}")
    [wake] = await office.wakes.sign_in_waits()
    api.models_status = 200

    await office.network_wait.poll(now=datetime.fromisoformat(wake.not_before))
    await office.scheduler.wait_idle(timeout=60)

    assert len(await office.runs.for_ticket(ticket.id)) == 1


async def test_ac10_unreachable_provider_waits_for_its_address(office: Office, api: FakeApi) -> None:
    office.preflight = Preflight(office)
    await connect(office)
    api.failure = httpx.ConnectError("[Errno 11001] getaddrinfo failed")

    ticket = await run_ticket(office, f"openrouter:{MODEL}")

    waits = [w.payload["network"]["api"] for w in await office.wakes.network_waits()]
    assert (await office.runs.for_ticket(ticket.id), waits) == ([], [CLOUD])


async def test_ac10_provider_answering_500_waits_for_network_not_sign_in(office: Office, api: FakeApi) -> None:
    office.preflight = Preflight(office)
    await connect(office)
    api.models_status = 500

    await run_ticket(office, f"openrouter:{MODEL}")

    assert (len(await office.wakes.network_waits()), await office.wakes.sign_in_waits()) == (1, [])


# ---- AC-15 / AC-16: a model without tool calling ---------------------------------------------------------------


async def test_ac15_model_with_tool_calling_is_saved_for_a_stage(office: Office, client: httpx.AsyncClient) -> None:
    await connect(office, models={MODEL: {"tools": True}})
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="x")
    await office.stages.start(ticket.key, template="code", by="Lan")
    await office.scheduler.wait_idle(timeout=60)

    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"stage": "build", "model": f"openrouter:{MODEL}"})

    assert (response.status_code, json.loads(response.json()["models_json"])) == (200, {"stages": {"build": {"model": f"openrouter:{MODEL}"}}})


async def test_ac15_model_without_tool_calling_is_422_and_not_saved(office: Office, client: httpx.AsyncClient) -> None:
    await connect(office, models={"no-tools": {"tools": False}})
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="x")

    response = await client.post(f"/api/tickets/{ticket.key}/models", json={"model": "openrouter:no-tools"})

    assert (response.status_code, "không hỗ trợ tool calling" in response.json()["error"], (await office.tickets.get(ticket.id)).models_json) == (422, True, None)


async def test_ac15_new_task_with_model_without_tool_calling_creates_no_ticket(office: Office, client: httpx.AsyncClient) -> None:
    await connect(office, models={"no-tools": {"tools": False}})
    before = len(await office.tickets.list(limit=100))

    response = await client.post("/api/tasks", json={"title": "Xuất hoá đơn CSV", "template": "code", "model": "openrouter:no-tools"})

    assert (response.status_code, len(await office.tickets.list(limit=100))) == (422, before)


async def test_ac16_office_model_without_tool_calling_fails_ticket_run_before_any_request(office: Office, api: FakeApi) -> None:
    await connect(office, models={"no-tools": {"tools": False}})
    office.settings.ai_model = "openrouter:no-tools"
    ticket = await office.tickets.create("Xuất hoá đơn CSV", description="x")
    await office.stages.start(ticket.key, template="code", by="Lan")
    await office.scheduler.wait_idle(timeout=60)

    run = await only_run(office, ticket)
    assert (run.status, "openrouter:no-tools" in (run.error or ""), api.chats()) == (RunStatus.FAILED, True, [])


async def chat_once(office: Office) -> Any:
    actor = await office.ensure_ai()
    conversation = await office.chat.dm(actor.id)
    await office.chat.post_user(conversation.id, "Hôm nay còn ticket nào chờ không?")
    await office.scheduler.wait_idle(timeout=60)
    [row] = await office.db.fetchall("SELECT status, error FROM runs WHERE kind = 'chat'")
    return row


async def test_ac16_chat_on_model_without_tool_calling_fails_before_any_request(office: Office, api: FakeApi) -> None:
    await connect(office, models={"no-tools": {"tools": False}})
    office.settings.ai_model = "openrouter:no-tools"

    row = await chat_once(office)

    assert (row["status"], "openrouter:no-tools" in row["error"], api.chats()) == ("failed", True, [])


async def test_ac16_chat_on_model_with_tool_calling_answers(office: Office, api: FakeApi) -> None:
    await connect(office)
    office.settings.ai_model = f"openrouter:{MODEL}"

    row = await chat_once(office)

    assert (row["status"], len(api.chats())) == ("succeeded", 1)


# ---- AC-17: context fill by the model's context window ------------------------------------------------------------


async def context_pct(office: Office) -> float:
    [row] = await office.db.fetchall("SELECT payload_json FROM run_events WHERE kind = 'context'")
    return json.loads(row["payload_json"])["pct"]


async def test_ac17_context_fill_uses_the_model_context_window(office: Office, api: FakeApi) -> None:
    await connect(office, models={MODEL: {"context_window": 32000}})
    api.replies = [answer({"prompt_tokens": 8000, "completion_tokens": 100})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert await context_pct(office) == 25


async def test_ac17_model_without_context_window_uses_the_office_setting(office: Office, api: FakeApi) -> None:
    await connect(office, models={})
    api.replies = [answer({"prompt_tokens": 8000, "completion_tokens": 100})]

    await run_ticket(office, f"openrouter:{MODEL}")

    assert await context_pct(office) == 4
