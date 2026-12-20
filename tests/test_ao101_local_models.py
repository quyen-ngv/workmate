"""AO-101 AC-7, AC-8: LLM servers on this machine offered as a connection. The machine is an httpx.MockTransport: a port
nobody serves refuses the connection, as a real closed port does; nothing leaves the process."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from minions.app import Office

from .test_providers import HEADERS, TOKEN, FakeApi, answer, api, claude, client, connect, office, only_run, run_ticket  # noqa: F401

QWEN = "qwen2.5-coder:32b"
LLAMA = "llama3.1:8b"
GEMMA = "gemma2:2b"  # an Ollama model without tool calling


class Machine:
    """127.0.0.1: `ollama` the models of an Ollama on 11434 with their capabilities, `openai` the ports answering an
    OpenAI-style GET /v1/models, `raw` a port answering that body as text; every other port refuses."""

    def __init__(self) -> None:
        self.ollama: dict[str, list[str]] | None = None
        self.openai: dict[int, list[str]] = {}
        self.raw: dict[int, str] = {}
        self.hosts: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hosts.add(request.url.host)
        port = request.url.port
        if port == 11434 and self.ollama is not None:
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": name} for name in self.ollama]})
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"capabilities": self.ollama[json.loads(request.content)["model"]]})
        if port in self.openai:
            return httpx.Response(200, json={"data": [{"id": model} for model in self.openai[port]]})
        if port in self.raw:
            return httpx.Response(200, text=self.raw[port])
        raise httpx.ConnectError("connection refused", request=request)


@pytest.fixture
def machine(office: Office) -> Machine:  # noqa: F811
    found = Machine()
    office.local_models.transport = httpx.MockTransport(found)
    return found


async def suggestions(client: httpx.AsyncClient) -> list[dict[str, Any]]:  # noqa: F811
    response = await client.get("/api/connections/local")
    return response.json()


# ---- AC-7: an Ollama running here is one click away, with its tool models only --------------------------------------


async def test_ao101_ac7_ollama_running_is_suggested_with_its_two_tool_models(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    machine.ollama = {QWEN: ["completion", "tools"], LLAMA: ["completion", "tools"], GEMMA: ["completion"]}

    found = await suggestions(client)

    assert found == [{"id": "ollama", "name": "Ollama", "base_url": "http://127.0.0.1:11434/v1", "models": {QWEN: {"tools": True}, LLAMA: {"tools": True}}}]  # TC-21


async def test_ao101_ac7_connection_made_from_the_suggestion_runs_a_turn(office: Office, client: httpx.AsyncClient, machine: Machine, api: FakeApi) -> None:  # noqa: F811
    machine.ollama = {QWEN: ["completion", "tools"]}
    [suggestion] = await suggestions(client)
    body = {"id": suggestion["id"], "use": "openai_compatible", "config": {"base_url": suggestion["base_url"], "models": suggestion["models"]}}
    await client.post("/api/connections", json=body)
    api.replies = [answer({"prompt_tokens": 900, "completion_tokens": 40})]

    run = await only_run(office, await run_ticket(office, f"ollama:{QWEN}"))

    assert (run.status, run.cost_usd, str(api.chats()[0].url)) == ("succeeded", 0.0, "http://127.0.0.1:11434/v1/chat/completions")  # TC-21


async def test_ao101_ac7_ollama_without_a_tool_model_is_not_suggested(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    machine.ollama = {GEMMA: ["completion"]}

    found = await suggestions(client)

    assert found == []  # TC-22


async def test_ao101_ac7_ollama_already_connected_is_not_suggested_again(office: Office, client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    machine.ollama = {QWEN: ["completion", "tools"]}
    await connect(office, "may-cua-lan", base_url="http://localhost:11434/v1", models={}, api_key="")

    found = await suggestions(client)

    assert found == []  # TC-23


async def test_ao101_ac7_openai_style_server_is_suggested_with_its_models(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    machine.openai = {1234: ["qwen2.5-7b-instruct"]}

    found = await suggestions(client)

    assert found == [{"id": "lmstudio", "name": "LM Studio", "base_url": "http://127.0.0.1:1234/v1", "models": {"qwen2.5-7b-instruct": {}}}]  # TC-21


# ---- AC-8: nothing running, nothing shown, no error ------------------------------------------------------------------


async def test_ao101_ac8_no_server_running_answers_an_empty_list(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    response = await client.get("/api/connections/local")

    assert (response.status_code, response.json()) == (200, [])  # TC-24


async def test_ao101_ac8_only_this_machine_is_asked(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    await suggestions(client)

    assert machine.hosts == {"127.0.0.1"}  # TC-24


async def test_ao101_ac8_port_answering_html_is_skipped_without_error(client: httpx.AsyncClient, machine: Machine) -> None:  # noqa: F811
    machine.raw = {8080: "<html><body>Bảng điều khiển router</body></html>"}
    machine.openai = {8000: ["Qwen/Qwen2.5-Coder-32B-Instruct"]}

    response = await client.get("/api/connections/local")

    assert (response.status_code, [s["id"] for s in response.json()]) == (200, ["vllm"])  # TC-25
