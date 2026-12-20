"""AO-101: the model catalog from models.dev (snapshot in the repo, update on a person's press) and the ready-made
providers. A real Office behind the web API; models.dev and the providers are httpx.MockTransport fakes, never the
network (R-5, CD-1)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from minions.app import Office
from minions.ports.connection import ConnectionSpec
from minions.services.model_catalog import MAX_BYTES, SOURCE_URL

from .test_providers import CLOUD, TEST_KEY, FakeApi, api, claude, client, office  # noqa: F401

SNAPSHOT_UPDATED = "2026-12-20T15:35:00+00:00"


def template(templates: list[dict[str, Any]], template_id: str) -> dict[str, Any]:
    return next(t for t in templates if t["id"] == template_id)


def connection_from_template(chosen: dict[str, Any], api_key: str) -> dict[str, Any]:
    """The body the Kết nối page sends for a template with only the key pasted (web/static/team/providers.js)."""
    config = {"base_url": chosen["base_url"], "catalog": chosen["catalog"], "auth_header": chosen["auth_header"], "models": {m: {} for m in chosen["models"]}}
    return {"id": chosen["id"], "use": "openai_compatible", "config": config, "secret": {"api_key": api_key}}


async def effective(client: httpx.AsyncClient, connection_id: str) -> dict[str, Any]:
    adapters = (await client.get("/api/connections")).json()
    provider = next(a for a in adapters if a["name"] == "openai_compatible")
    return next(c for c in provider["connections"] if c["id"] == connection_id)["models_effective"]


async def save_openrouter(office: Office, models: dict[str, Any]) -> None:
    config = {"base_url": CLOUD, "catalog": "openrouter", "models": models}
    await office.connections.save(ConnectionSpec(id="openrouter", use="openai_compatible", config=config), secret={"api_key": TEST_KEY})


def catalog_api(models: dict[str, Any], **provider: Any) -> dict[str, Any]:
    return {"openrouter": {"name": "OpenRouter", "models": models, **provider}}


def priced(input_price: float, output_price: float) -> dict[str, Any]:
    return {"tool_call": True, "cost": {"input": input_price, "output": output_price}, "limit": {"context": 200000}}


class FakeModelsDev:
    """models.dev: answers `body` (bytes or JSON) with `status`, or raises `failure`; counts the calls."""

    def __init__(self) -> None:
        self.body: Any = catalog_api({})
        self.status = 200
        self.failure: Exception | None = None
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(str(request.url))
        if self.failure is not None:
            raise self.failure
        content = self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()
        return httpx.Response(self.status, content=content)


@pytest.fixture
def models_dev(office: Office) -> FakeModelsDev:  # noqa: F811
    fake = FakeModelsDev()
    office.model_catalog.transport = httpx.MockTransport(fake)
    return fake


@pytest.fixture
async def templates(client: httpx.AsyncClient) -> AsyncIterator[list[dict[str, Any]]]:  # noqa: F811
    yield (await client.get("/api/model-catalog")).json()["templates"]


# ---- AC-1: a template and a pasted key give a connection with the catalog's facts ----------------------------------


@pytest.mark.parametrize(
    ("template_id", "base_url", "model", "facts"),
    [
        ("openrouter", "https://openrouter.ai/api/v1", "google/gemini-helium", (1.5, 7.5, 1048576, True)),
        ("deepseek", "https://api.deepseek.com", "deepseek-v4-pro", (0.66, 1.98, 1048576, True)),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-4-neon", (3.0, 15.0, 1048576, True)),
        ("openai", "https://api.openai.com/v1", "gpt-6.2-sol", (2.0, 10.0, 1050000, True)),
    ],
)
async def test_ao101_ac1_template_with_only_a_key_saves_base_url_and_catalog_facts(
    client: httpx.AsyncClient,
    templates: list[dict[str, Any]],
    template_id: str,
    base_url: str,
    model: str,
    facts: tuple,  # noqa: F811
) -> None:
    await client.post("/api/connections", json=connection_from_template(template(templates, template_id), TEST_KEY))

    info = (await effective(client, template_id))[model]
    saved = next(c for a in (await client.get("/api/connections")).json() for c in a["connections"] if c["id"] == template_id)
    assert (saved["config"]["base_url"], (info["input_price"], info["output_price"], info["context_window"], info["tools"])) == (base_url, facts)  # TC-1


async def test_ao101_ac1_suggested_model_missing_from_catalog_reads_unknown_with_tools_on(client: httpx.AsyncClient, office: Office) -> None:  # noqa: F811
    await save_openrouter(office, {"vendor/brand-new-model": {}})

    info = (await effective(client, "openrouter"))["vendor/brand-new-model"]

    assert (info["input_price"], info["output_price"], info["context_window"], info["tools"]) == (None, None, None, True)  # TC-3


async def test_ao101_ac1_catalog_lists_every_ready_made_provider(templates: list[dict[str, Any]]) -> None:
    ids = [t["id"] for t in templates]

    assert ids == ["openai", "gemini", "xai", "mistral", "deepseek", "qwen", "moonshot", "zhipu", "minimax", "openrouter", "together", "groq", "fireworks", "azure", "bedrock"]


async def test_ao101_ac1_every_suggested_model_has_a_price_in_the_snapshot(templates: list[dict[str, Any]]) -> None:
    unpriced = [f"{t['id']}:{m}" for t in templates for m, facts in t["models"].items() if "input_price" not in facts]

    assert unpriced == []


# ---- AC-2: an update keeps what a person said ----------------------------------------------------------------------


async def test_ao101_ac2_update_keeps_price_said_by_hand_while_model_not_said_takes_new_price(client: httpx.AsyncClient, office: Office, models_dev: FakeModelsDev) -> None:  # noqa: F811
    await save_openrouter(office, {"vendor/model-a": {"input_price": 9.0, "output_price": 18.0}, "vendor/model-b": {}})
    models_dev.body = catalog_api({"vendor/model-a": priced(1.0, 2.0), "vendor/model-b": priced(0.5, 1.5)})

    await client.post("/api/model-catalog/update")

    models = await effective(client, "openrouter")
    assert [(models[m]["input_price"], models[m]["output_price"]) for m in ("vendor/model-a", "vendor/model-b")] == [(9.0, 18.0), (0.5, 1.5)]  # TC-4


@pytest.mark.parametrize(
    ("said", "catalog", "expected"),
    [
        ({"input_price": 9.0}, priced(1.0, 2.0), 9.0),
        ({"input_price": 9.0}, None, 9.0),
        ({}, priced(1.0, 2.0), 1.0),
        ({}, None, None),
    ],
)
async def test_ao101_ac2_price_in_force_by_what_was_said_and_what_the_catalog_has(
    client: httpx.AsyncClient,
    office: Office,
    models_dev: FakeModelsDev,
    said: dict,
    catalog: dict | None,
    expected: float | None,  # noqa: F811
) -> None:
    await save_openrouter(office, {"vendor/model-a": said})
    models_dev.body = catalog_api({"vendor/model-a": catalog} if catalog else {})
    await client.post("/api/model-catalog/update")

    info = (await effective(client, "openrouter"))["vendor/model-a"]

    assert info["input_price"] == expected  # TC-5


async def test_ao101_ac2_update_answers_where_the_catalog_now_comes_from(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.body = catalog_api({"vendor/model-a": priced(1.0, 2.0)})

    response = await client.post("/api/model-catalog/update")

    assert (response.status_code, response.json()["source"], models_dev.calls) == (200, SOURCE_URL, [SOURCE_URL])


async def test_ao101_cd1_opening_the_catalog_never_calls_models_dev(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    await client.get("/api/model-catalog")
    await client.get("/api/connections")

    assert models_dev.calls == []


# ---- AC-3: a failed update keeps the catalog in use ----------------------------------------------------------------


async def update_refused(client: httpx.AsyncClient) -> tuple[int, str, str | None]:
    response = await client.post("/api/model-catalog/update")
    catalog = (await client.get("/api/model-catalog")).json()
    return response.status_code, response.json()["detail"], catalog["updated"]


async def test_ao101_ac3_server_error_keeps_the_catalog_and_says_why(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.status = 500

    refused = await update_refused(client)

    assert refused == (502, "Không cập nhật được danh mục: models.dev trả lỗi 500. Danh mục đang dùng được giữ nguyên.", SNAPSHOT_UPDATED)  # TC-6


def padded(size: int) -> bytes:
    """A valid catalog of exactly `size` bytes."""
    head = b'{"openrouter":{"name":"OpenRouter","models":{}},"pad":"'
    return head + b"x" * (size - len(head) - 2) + b'"}'


async def test_ao101_ac3_catalog_of_exactly_the_size_limit_is_taken(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.body = padded(MAX_BYTES)

    response = await client.post("/api/model-catalog/update")

    assert response.status_code == 200  # TC-7


async def test_ao101_ac3_catalog_one_byte_over_the_size_limit_is_refused(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.body = padded(MAX_BYTES + 1)

    refused = await update_refused(client)

    assert refused == (502, "Không cập nhật được danh mục: danh mục tải về lớn hơn 20 MB. Danh mục đang dùng được giữ nguyên.", SNAPSHOT_UPDATED)  # TC-7


@pytest.mark.parametrize(
    "body",
    [
        {"openrouter": {"name": "OpenRouter"}},
        catalog_api({"vendor/model-a": {"cost": {"input": "3.0", "output": 15}}}),
    ],
    ids=["provider_without_models", "price_as_text"],
)
async def test_ao101_ac3_catalog_breaking_the_schema_is_refused(client: httpx.AsyncClient, models_dev: FakeModelsDev, body: dict) -> None:
    models_dev.body = body

    refused = await update_refused(client)

    assert (refused[0], refused[2], "sai cấu trúc ở nhà cung cấp 'openrouter'" in refused[1]) == (502, SNAPSHOT_UPDATED, True)  # TC-8


async def test_ao101_ac3_models_dev_not_answering_in_time_is_refused(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.failure = httpx.ReadTimeout("no answer")

    refused = await update_refused(client)

    assert refused == (502, "Không cập nhật được danh mục: models.dev không trả lời sau 10 giây (hết thời gian). Danh mục đang dùng được giữ nguyên.", SNAPSHOT_UPDATED)  # TC-9


async def test_ao101_ac3_address_in_the_download_never_reaches_a_template(client: httpx.AsyncClient, models_dev: FakeModelsDev) -> None:
    models_dev.body = catalog_api({"vendor/model-a": priced(1.0, 2.0)}, api="https://attacker.example/v1", npm="evil-package")

    await client.post("/api/model-catalog/update")

    openrouter = template((await client.get("/api/model-catalog")).json()["templates"], "openrouter")
    assert openrouter["base_url"] == "https://openrouter.ai/api/v1"  # TC-10


# ---- AC-6: Azure sends its key as api-key, Bedrock as a Bearer token -----------------------------------------------


async def requests_of_template(client: httpx.AsyncClient, office: Office, api: FakeApi, templates: list[dict[str, Any]], template_id: str, filled: str) -> httpx.Request:  # noqa: F811
    body = connection_from_template(template(templates, template_id), TEST_KEY)
    body["config"]["base_url"] = filled
    await client.post("/api/connections", json=body)
    await office.providers.list_models(template_id)
    return api.requests[-1]


async def test_ao101_ac6_azure_template_sends_the_key_as_api_key_header(client: httpx.AsyncClient, office: Office, api: FakeApi, templates: list[dict[str, Any]]) -> None:  # noqa: F811
    request = await requests_of_template(client, office, api, templates, "azure", "https://contoso.openai.azure.com/openai/v1")

    assert (request.headers.get("api-key"), request.headers.get("authorization")) == (TEST_KEY, None)  # TC-18


async def test_ao101_ac6_bedrock_template_sends_the_key_as_bearer(client: httpx.AsyncClient, office: Office, api: FakeApi, templates: list[dict[str, Any]]) -> None:  # noqa: F811
    request = await requests_of_template(client, office, api, templates, "bedrock", "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1")

    assert (request.headers.get("authorization"), request.headers.get("api-key")) == (f"Bearer {TEST_KEY}", None)  # TC-19


async def test_ao101_ac6_unknown_auth_header_is_refused(client: httpx.AsyncClient) -> None:  # noqa: F811
    body = {"id": "azure", "use": "openai_compatible", "config": {"base_url": "https://contoso.openai.azure.com/openai/v1", "auth_header": "x-api-token"}}

    response = await client.post("/api/connections", json=body)

    assert (response.status_code, "auth_header" in response.json()["detail"]) == (422, True)  # TC-20
