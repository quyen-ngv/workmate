"""Where each runtime's API lives and how a person signs the runtime in (AO-36, AO-49).

Kept in domain so services (preflight, network_wait) and engine (failures, executor) share it without services
importing engine.
"""

from __future__ import annotations

from collections.abc import Mapping

# The API each runtime calls; settings.network_probe_urls replaces one runtime's address without losing the others.
DEFAULT_API_URLS = {"Claude": "https://api.anthropic.com", "Kiro": "https://q.us-east-1.amazonaws.com"}

SIGN_IN = {"kiro": "kiro-cli login", "claude": "claude rồi gõ /login"}


def sign_in_command(runtime: str) -> str:
    """What a person does on the office machine to sign the runtime in. Any other runtime is a model provider's
    connection id (AO-69): its API key is set in the settings."""
    return SIGN_IN.get(runtime.lower().split(":")[0], f"sửa API key của kết nối {runtime} ở Cài đặt › Kết nối")


def api_url(runtime: str, urls: Mapping[str, str], env: Mapping[str, str]) -> str:
    """The API address a runtime calls, probed while its tickets wait for the network (AO-36). Claude follows
    ANTHROPIC_BASE_URL when the machine sets one (a company proxy)."""
    if runtime == "Claude" and env.get("ANTHROPIC_BASE_URL"):
        return env["ANTHROPIC_BASE_URL"]
    return urls.get(runtime) or DEFAULT_API_URLS[runtime]
