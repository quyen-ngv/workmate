"""LLM servers running on this machine (AO-101 AC-7, AC-8): Ollama, LM Studio, vLLM and llama.cpp at their default ports,
offered on the Kết nối page as a provider connection one click away.

Only 127.0.0.1 is asked, only when the page asks, one second per port. A port that does not answer, or answers something
else, is no suggestion and no error: most machines run none of them.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from minions.services.providers import PROVIDER_USE, is_local

if TYPE_CHECKING:
    from minions.app import Office

PROBE_TIMEOUT_S = 1.0


@dataclass(frozen=True)
class LocalServer:
    id: str  # the suggested connection id, so its models read "ollama:qwen2.5-coder:32b"
    name: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


OLLAMA = LocalServer("ollama", "Ollama", 11434)
SERVERS = (OLLAMA, LocalServer("lmstudio", "LM Studio", 1234), LocalServer("vllm", "vLLM", 8000), LocalServer("llamacpp", "llama.cpp", 8080))


class LocalModels:
    def __init__(self, office: Office) -> None:
        self.office = office
        self.transport: Any = None  # tests: an httpx.MockTransport instead of the servers

    async def suggestions(self) -> list[dict[str, Any]]:
        """One suggestion per server that answers and has a model to offer, skipping a port a provider connection already
        uses: {"id", "name", "base_url", "models": {model: facts}}. Ollama offers only its models with tool calling."""
        taken = await self._taken_ports()
        servers = [server for server in SERVERS if server.port not in taken]
        async with httpx.AsyncClient(transport=self.transport, timeout=PROBE_TIMEOUT_S, follow_redirects=False) as client:
            found = await asyncio.gather(*(self._probe(client, server) for server in servers))
        return [{"id": server.id, "name": server.name, "base_url": server.base_url, "models": models} for server, models in zip(servers, found, strict=True) if models]

    async def _taken_ports(self) -> set[int]:
        ports = set()
        for spec in await self.office.connections.list():
            base_url = str(spec.config.get("base_url") or "")
            if spec.use == PROVIDER_USE and is_local(base_url):
                ports.add(urlsplit(base_url).port)
        return ports

    async def _probe(self, client: httpx.AsyncClient, server: LocalServer) -> dict[str, dict[str, Any]]:
        """The server's models to offer; {} when it does not answer like the server it should be."""
        try:
            if server == OLLAMA:
                return await self._ollama_models(client)
            response = await client.get(f"{server.base_url}/models")
            response.raise_for_status()
            return {str(model["id"]): {} for model in response.json()["data"]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return {}

    async def _ollama_models(self, client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
        """Ollama's models whose capabilities name "tools" (POST /api/show): the others cannot do a ticket's work."""
        root = f"http://127.0.0.1:{OLLAMA.port}"
        response = await client.get(f"{root}/api/tags")
        response.raise_for_status()
        names = [str(model["name"]) for model in response.json()["models"]]
        shown = await asyncio.gather(*(client.post(f"{root}/api/show", json={"model": name}) for name in names))
        with_tools = {}
        for name, show in zip(names, shown, strict=True):
            show.raise_for_status()
            if "tools" in (show.json().get("capabilities") or []):
                with_tools[name] = {"tools": True}
        return with_tools
