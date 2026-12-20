"""The model catalog (AO-101 R-1): prices, context window and tool calling of the providers' models, from models.dev
(MIT, https://github.com/sst/models.dev).

The repo ships a reduced snapshot (data/models_dev.json). The office downloads the catalog again only when a person
presses "Cập nhật danh mục" (CD-1): one GET with a timeout and a size limit, every provider it keeps checked against a
schema, the file written whole and then swapped in. Anything wrong keeps the catalog in use. Only the model facts are
kept: an address or a command in the download is never read, so it can never be called or run.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from minions.domain.provider_templates import CATALOG_PROVIDERS, TEMPLATES

log = logging.getLogger(__name__)

SOURCE_URL = "https://models.dev/api.json"
SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "models_dev.json"
UPDATED_FILE = "model-catalog.json"
TIMEOUT_S = 10.0
MAX_BYTES = 20_000_000  # the whole api.json was 7.1 MB on 20/12/2026


class CatalogUpdateError(Exception):
    """The catalog could not be downloaded or read; the one in use stays."""


class _Cost(BaseModel):
    input: float | None = Field(default=None, ge=0, strict=True)
    output: float | None = Field(default=None, ge=0, strict=True)


class _Limit(BaseModel):
    context: int | None = Field(default=None, ge=0, strict=True)


class _Modalities(BaseModel):
    input: list[str] = Field(default_factory=list)


class _Model(BaseModel):
    tool_call: bool | None = None
    reasoning: bool | None = None
    cost: _Cost | None = None
    limit: _Limit | None = None
    modalities: _Modalities | None = None


class _Provider(BaseModel):
    name: str
    models: dict[str, _Model]


def _facts(model: _Model) -> dict[str, Any]:
    """One model as the office keeps it: the names of ModelInfo (adapters/openai_compatible.py), unknown ones left out."""
    facts: dict[str, Any] = {
        "input_price": model.cost.input if model.cost else None,
        "output_price": model.cost.output if model.cost else None,
        "context_window": (model.limit.context or None) if model.limit else None,
        "tools": model.tool_call,
        "reasoning": model.reasoning,
        "vision": "image" in model.modalities.input if model.modalities else None,
    }
    return {name: value for name, value in facts.items() if value is not None}


def reduce(data: Any) -> dict[str, dict[str, Any]]:
    """The providers of CATALOG_PROVIDERS in a models.dev api.json, reduced to their models' facts.

    Raises:
        CatalogUpdateError: the data is not an object, holds none of these providers, or one of them breaks the schema.
    """
    if not isinstance(data, dict):
        raise CatalogUpdateError("danh mục tải về không phải object JSON")
    providers = {}
    for provider_id in CATALOG_PROVIDERS:
        if provider_id not in data:
            continue
        try:
            provider = _Provider.model_validate(data[provider_id])
        except ValidationError as exc:
            raise CatalogUpdateError(f"danh mục tải về sai cấu trúc ở nhà cung cấp '{provider_id}' ({exc.error_count()} lỗi)") from None
        providers[provider_id] = {"name": provider.name, "models": {model_id: _facts(model) for model_id, model in provider.models.items()}}
    if not providers:
        raise CatalogUpdateError("danh mục tải về không có nhà cung cấp nào office dùng")
    return providers


class ModelCatalog:
    def __init__(self, data_dir: Path) -> None:
        self.updated_path = data_dir / UPDATED_FILE
        self.transport: Any = None  # tests: an httpx.MockTransport instead of models.dev
        self._catalog: dict[str, Any] | None = None

    def catalog(self) -> dict[str, Any]:
        """{"source", "updated", "providers": {id: {"name", "models": {id: facts}}}}: the last update, else the snapshot."""
        if self._catalog is None:
            self._catalog = self._read()
        return self._catalog

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self.updated_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except ValueError:
            log.info("model catalog: %s cannot be read, the snapshot is used", self.updated_path.name)
        return json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    def model(self, provider_id: str | None, model_id: str) -> dict[str, Any]:
        """What the catalog knows of one model of a provider; {} when it knows nothing."""
        if not provider_id:
            return {}
        provider = self.catalog()["providers"].get(provider_id) or {}
        return dict((provider.get("models") or {}).get(model_id) or {})

    def templates(self) -> list[dict[str, Any]]:
        """The ready-made providers (domain/provider_templates.py), each suggested model with what the catalog knows."""
        return [{**asdict(t), "models": {m: self.model(t.catalog, m) for m in t.models}} for t in TEMPLATES]

    def summary(self) -> dict[str, Any]:
        """Where the catalog in use comes from and when, with its size; never the models themselves."""
        catalog = self.catalog()
        providers = catalog["providers"]
        return {
            "source": catalog.get("source", SOURCE_URL),
            "updated": catalog.get("updated"),
            "providers": len(providers),
            "models": sum(len(p.get("models") or {}) for p in providers.values()),
        }

    async def update(self) -> dict[str, Any]:
        """Download the catalog again and use it from now on; providers the download lacks keep what they had.

        Raises:
            CatalogUpdateError: models.dev did not answer in time, answered an error, too much or a broken catalog.
        """
        try:
            downloaded = reduce(await self._download())
        except CatalogUpdateError as exc:
            log.info("model catalog: update refused, the catalog in use stays (%s)", exc)  # never the downloaded content
            raise
        providers = {**self.catalog()["providers"], **downloaded}
        catalog = {"source": SOURCE_URL, "updated": datetime.now(UTC).isoformat(timespec="seconds"), "providers": providers}
        temporary = self.updated_path.with_suffix(".tmp")
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.updated_path)
        self._catalog = catalog
        return self.summary()

    async def _download(self) -> Any:
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=TIMEOUT_S, follow_redirects=False) as client, client.stream("GET", SOURCE_URL) as response:
                if response.status_code != 200:
                    raise CatalogUpdateError(f"models.dev trả lỗi {response.status_code}")
                chunks = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise CatalogUpdateError(f"danh mục tải về lớn hơn {MAX_BYTES // 1_000_000} MB")
                    chunks.append(chunk)
        except httpx.TimeoutException:
            raise CatalogUpdateError(f"models.dev không trả lời sau {int(TIMEOUT_S)} giây (hết thời gian)") from None
        except httpx.HTTPError as exc:
            raise CatalogUpdateError(f"không gọi được models.dev ({type(exc).__name__})") from None
        try:
            return json.loads(b"".join(chunks))
        except ValueError:
            raise CatalogUpdateError("models.dev không trả JSON") from None
