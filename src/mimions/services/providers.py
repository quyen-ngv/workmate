"""Model providers (AO-69): the connections `openai_compatible` whose id prefixes a model chain "<id>:<model>".

The router and the executor decide synchronously which runtime a model runs on, so the ids (and API addresses) of the
provider connections are kept in memory: read when the office opens, read again whenever a connection is saved or
removed. Everything else (the model's facts, the API key) is read from the connection when a run asks for it; the key
stays inside the adapter's client and is never handed to a caller.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from mimions.adapters import registry
from mimions.adapters.openai_compatible import NAME, ModelInfo, OpenAICompatible, merge_models
from mimions.domain.cli_agents import RESERVED_PREFIXES, profile_of
from mimions.domain.run import Usage, split_model
from mimions.ports.connection import ConnectionSpec, ConnectorError

if TYPE_CHECKING:
    from mimions.app import Office

PROVIDER_USE = NAME
RESERVED_IDS = ("claude", *sorted(RESERVED_PREFIXES))  # R-2: these prefixes already name a runtime (AO-70: the CLIs)
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class Provider:
    """One run's provider and model. `client` holds the API key; close it when the turn ends."""

    id: str
    base_url: str
    model: str
    info: ModelInfo
    client: OpenAICompatible


def is_local(base_url: str) -> bool:
    return (urlsplit(base_url).hostname or "").lower() in LOCAL_HOSTS


def cost(usage: Usage, info: ModelInfo, base_url: str) -> float | None:
    """R-3: input tokens × input price + output tokens × output price (USD per million). No price given: 0 on this
    machine, None (not measurable) elsewhere; None too when the provider reported no tokens."""
    if info.input_price is None and info.output_price is None:
        return 0.0 if is_local(base_url) else None
    if usage.unmeasured:
        return None
    total = usage.input_tokens * (info.input_price or 0.0) + usage.output_tokens * (info.output_price or 0.0)
    return round(total / 1_000_000, 6)


class ProviderService:
    def __init__(self, office: Office) -> None:
        self.office = office
        self.transport: Any = None  # tests: an httpx.MockTransport instead of the provider
        self._known: dict[str, str] = {}  # provider connection id → base_url, enabled or not

    async def refresh(self) -> None:
        """Read the provider connections again (at start-up, after a connection is saved or removed)."""
        known = {}
        for spec in await self.office.connections.list():
            if spec.use == PROVIDER_USE:
                known[spec.id] = str(spec.config.get("base_url") or "").rstrip("/")
        self._known = known

    def is_provider(self, model: str | None) -> bool:
        """The model's prefix names a provider connection (R-1); any other model runs as before."""
        prefix, name = split_model(model)
        return bool(name) and prefix in self._known

    def runtime_name(self, model: str | None) -> str:
        """The runtime a model runs on, as people read it: a CLI's name ("Kiro", "Codex"…), the provider's connection id
        or "Claude"."""
        profile = profile_of(model)
        if profile is not None:
            return profile.name
        if self.is_provider(model):
            return split_model(model)[0]
        return "Claude"

    def api_url(self, runtime: str) -> str | None:
        """The API address of a provider (by its connection id), None for any other runtime."""
        return self._known.get(runtime)

    async def client(self, connection_id: str) -> OpenAICompatible:
        """A client of the provider with its API key, read from the secret file now. Raises ConnectorError."""
        spec = await self.office.connections.get(connection_id)
        if spec is None or spec.use != PROVIDER_USE:
            raise ConnectorError("unconfigured", f"chưa có kết nối nhà cung cấp '{connection_id}'")
        if not spec.enabled:
            raise ConnectorError("unconfigured", f"kết nối nhà cung cấp '{connection_id}' đang tắt; bật lại ở Cài đặt › Kết nối hoặc chọn model khác")
        return registry.build(spec, self.office.connections.secret(spec), transport=self.transport)

    async def model_info(self, model: str | None) -> ModelInfo | None:
        """What the connection and the model catalog say about the model; None for a model of another runtime."""
        if not self.is_provider(model):
            return None
        prefix, name = split_model(model)
        spec = await self.office.connections.get(prefix)
        if spec is None:
            return None
        return self.effective_models(spec, [name])[name]

    def effective_models(self, spec: ConnectionSpec, names: list[str] | None = None) -> dict[str, ModelInfo]:
        """The facts in force of the connection's models (`names`, else every model it lists): R-1, what a person said
        wins and the catalog fills the rest; a flag nobody knows reads as tools on, vision and reasoning off."""
        config = registry.validate(spec)
        found = {}
        for name in config.models if names is None else names:
            said = config.models.get(name)
            facts = {**self.office.model_catalog.model(config.catalog, name), **(said.model_dump(exclude_none=True) if said else {})}
            found[name] = ModelInfo(**{"tools": True, "vision": False, "reasoning": False, **facts})
        return found

    async def resolve(self, model: str) -> Provider:
        """The provider and model a turn of `model` calls. Raises ConnectorError when the connection is missing or off."""
        prefix, name = split_model(model)
        info = await self.model_info(model) or ModelInfo()
        client = await self.client(prefix)
        return Provider(id=prefix, base_url=client.config.base_url, model=name, info=info, client=client)

    async def check_tools(self, model: str | None) -> None:
        """Raises ValueError when the model is a provider's model declared without tool calling (AO-69 Q5)."""
        info = await self.model_info(model)
        if info is not None and not info.tools:
            prefix = split_model(model)[0]
            raise ValueError(f"Model {model} không hỗ trợ tool calling (khai ở kết nối {prefix}), nên không làm được việc cần tool; chọn model khác")

    async def list_models(self, connection_id: str) -> list[str]:
        """The model ids the provider's GET /models names. Raises ConnectorError."""
        client = await self.client(connection_id)
        try:
            return await client.list_models()
        finally:
            await client.close()

    async def refresh_models(self, connection_id: str) -> list[str]:
        """Add the models GET /models names to the connection, keeping the ones a person added and what they said."""
        found = await self.list_models(connection_id)
        spec = await self.office.connections.get(connection_id)
        if spec is None:
            return []
        models = merge_models(dict(spec.config.get("models") or {}), found)
        await self.office.connections.save(spec.model_copy(update={"config": {**spec.config, "models": models}}))
        return sorted(models)
