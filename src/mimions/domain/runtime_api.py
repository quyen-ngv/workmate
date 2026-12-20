"""Where each runtime's API lives and how a person signs the runtime in (AO-36, AO-49).

Kept in domain so services (preflight, network_wait) and engine (failures, executor) share it without services
importing engine.
"""

from __future__ import annotations

from collections.abc import Mapping

from mimions.domain.cli_agents import PROFILES, profile_named

# The API each runtime calls; settings.network_probe_urls replaces one runtime's address without losing the others. A
# CLI that calls whatever its own settings say (Codex, Gemini CLI, opencode, Qwen Code) has none.
DEFAULT_API_URLS = {"Claude": "https://api.anthropic.com", **{p.name: p.api for p in PROFILES.values() if p.api}}

SIGN_IN = {"claude": "claude rồi gõ /login", **{p.prefix: p.sign_in for p in PROFILES.values()}}
# Claude signed in with the office's own token (AO-98): a new token, never the machine owner's `/login`
TOKEN_SIGN_IN = "tạo token mới bằng `claude setup-token` rồi nhập ở Cài đặt › Kết nối › Claude"
# Claude signed in with the office's own Anthropic API key (AO-101)
KEY_SIGN_IN = "tạo API key mới ở console.anthropic.com rồi nhập ở Cài đặt › Kết nối › Claude"


def sign_in_hint(runtime: str) -> str:
    """What a person does to sign the runtime in, as the words that follow "Mở terminal trên máy đó,"."""
    return f"chạy `{sign_in_command(runtime)}`"


def sign_in_command(runtime: str) -> str:
    """What a person does on the office machine to sign the runtime in. Any other runtime is a model provider's
    connection id (AO-69): its API key is set in the settings."""
    profile = profile_named(runtime)
    if profile is not None:
        return profile.sign_in
    return SIGN_IN.get(runtime.lower().split(":")[0], f"sửa API key của kết nối {runtime} ở Cài đặt › Kết nối")


def install_command(runtime: str) -> str:
    """How a person installs the CLI of a runtime on the office machine ("" for a runtime that is no CLI)."""
    profile = profile_named(runtime)
    return profile.install if profile is not None else ""


def api_url(runtime: str, urls: Mapping[str, str], env: Mapping[str, str]) -> str | None:
    """The API address a runtime calls, probed while its tickets wait for the network (AO-36); None for a CLI with no
    fixed address unless network_probe_urls names one. Claude follows ANTHROPIC_BASE_URL when the machine sets one (a
    company proxy)."""
    if runtime == "Claude" and env.get("ANTHROPIC_BASE_URL"):
        return env["ANTHROPIC_BASE_URL"]
    return urls.get(runtime) or DEFAULT_API_URLS.get(runtime)
