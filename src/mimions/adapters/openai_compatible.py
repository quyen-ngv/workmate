"""A model provider that speaks the OpenAI Chat Completions API (AO-69): OpenAI, OpenRouter, Gemini's OpenAI endpoint,
DeepSeek, Qwen/DashScope, Mistral, Groq…, and local servers (Ollama, LM Studio, vLLM, llama.cpp) on localhost.

The connection id is the prefix of the model chain "<id>:<model>" (runtimes/openai_compat.py runs the turns). The API
key is the optional secret `api_key`: a local server has none, and then no Authorization header is sent at all.
"""

from __future__ import annotations

from typing import Any, ClassVar, Literal

import httpx
from pydantic import BaseModel, Field, field_validator

from mimions.adapters._http import TIMEOUT_S, Http, tls
from mimions.domain.provider_templates import API_KEY_HEADER
from mimions.ports.connection import Capability, ConnectorError, Health

NAME = "openai_compatible"
LABEL = "Nhà cung cấp model"
CHAT_TIMEOUT_S = 600.0  # one answer of a large model on a slow local machine


class ModelInfo(BaseModel):
    """What a person says about one model of the provider. Prices in USD per million tokens; None = not said, so the
    model catalog (AO-101) tells, and a flag nobody knows reads as tools on, vision and reasoning off."""

    input_price: float | None = Field(default=None, ge=0)
    output_price: float | None = Field(default=None, ge=0)
    context_window: int | None = Field(default=None, gt=0)
    tools: bool | None = None  # tool calling: a model without it cannot work a ticket (AO-69 Q5)
    vision: bool | None = None
    reasoning: bool | None = None  # takes `reasoning_effort`


class ProviderConfig(BaseModel):
    base_url: str = Field(description="Địa chỉ API, vd https://openrouter.ai/api/v1 hoặc http://localhost:11434/v1")
    models: dict[str, ModelInfo] = Field(default_factory=dict, description="id model → giá, context window, cờ tools/vision/reasoning")
    catalog: str | None = Field(default=None, description="id nhà cung cấp trong danh mục models.dev, vd openrouter: giá/context của model chưa khai lấy từ đó")
    auth_header: Literal["bearer", "api-key"] = Field(default="bearer", description="Cách gửi API key: Authorization Bearer, hoặc header api-key (Azure OpenAI)")

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.lower().startswith(("http://", "https://")):
            raise ValueError("base_url phải bắt đầu bằng http:// hoặc https://")
        return value


def merge_models(known: dict[str, Any], found: list[str]) -> dict[str, Any]:
    """The provider's models after a refresh: every model a person listed (with what they said about it) plus the ones
    GET /models named that were not listed yet."""
    merged = dict(known)
    for model_id in found:
        merged.setdefault(model_id, {})  # nothing said: the catalog tells
    return merged


class OpenAICompatible:
    name: ClassVar[str] = NAME
    title: ClassVar[str] = "Nhà cung cấp model (OpenAI-compatible)"
    capabilities: ClassVar[frozenset[Capability]] = frozenset()
    config_schema: ClassVar[type[BaseModel]] = ProviderConfig
    secret_fields: ClassVar[tuple[str, ...]] = ("api_key",)
    optional_secret_fields: ClassVar[tuple[str, ...]] = ("api_key",)

    def __init__(self, config: ProviderConfig, secret: dict[str, str], *, transport: Any = None) -> None:
        self.config = config
        api_key = secret.get("api_key") or ""
        headers = {}
        if api_key:
            headers = {"api-key": api_key} if config.auth_header == API_KEY_HEADER else {"Authorization": f"Bearer {api_key}"}
        client = httpx.AsyncClient(
            base_url=config.base_url, headers=headers, transport=transport, verify=tls(transport), timeout=httpx.Timeout(CHAT_TIMEOUT_S, connect=TIMEOUT_S)
        )
        self.http = Http(client, label=LABEL)

    async def list_models(self) -> list[str]:
        """The model ids GET /models names."""
        response = await self.http.request("GET", "/models")
        try:
            data = response.json().get("data") or []
        except (ValueError, AttributeError):
            raise ConnectorError("invalid", f"{LABEL}: GET /models không trả JSON danh sách model") from None
        return [str(item["id"]) for item in data if isinstance(item, dict) and item.get("id")]

    async def chat(self, body: dict[str, Any]) -> dict[str, Any]:
        """One POST /chat/completions."""
        response = await self.http.request("POST", "/chat/completions", json=body)
        try:
            reply = response.json()
        except ValueError:
            raise ConnectorError("invalid", f"{LABEL}: POST /chat/completions không trả JSON") from None
        if not isinstance(reply, dict) or not reply.get("choices"):
            raise ConnectorError("invalid", f"{LABEL}: POST /chat/completions trả lời không có choices")
        return reply

    async def test(self) -> Health:
        found = await self.list_models()
        return Health(state="ok", detail=f"{len(found)} model")

    async def close(self) -> None:
        await self.http.close()
