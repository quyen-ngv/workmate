"""Kiro CLI as an actor runtime: the ACP runtime of acp.py (AO-70) with what only Kiro does.

`kiro-cli acp --agent-engine=v3 --auth-method=cli` runs the agent; acp.py speaks ACP with it (gate, office tools,
resume, cancel). Kiro adds:

- Model and effort: an actor whose model is "kiro" uses Kiro's default; "kiro:<model id>" picks one. The model id goes
  in `_meta.kiro.modelId` of `session/new`; then, from what the session advertises (engine v3: `configOptions` with ids
  `model` and `effortLevel`; v2: `models.availableModels`), the office sets the model and the effort it was asked for,
  only to a value that is advertised. What a session advertised is kept (`KiroAcpRuntime.options()`): the settings
  page offers those models and effort levels.
- Permission requests of engine v3 name the tool, the file and the command in `_meta.kiro` (`_consent_view`).
- Kiro asks which shell the client's terminals run (`_kiro/terminal/shell_type`) and may ask to open a page.
- Usage: Kiro meters in credits. They are read from `session_info_update` (`_meta.kiro.kind = "turn_completion"`, v3),
  `_kiro.dev/metadata` (`credits`, v2) and a standard `usage_update` cost; tokens from `PromptResponse.usage` when given.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import sys
from pathlib import Path
from typing import Any

from minions.core.kiro_cli import find_kiro_cli
from minions.domain.cli_agents import KIRO, cli_model
from minions.domain.run import Usage
from minions.proctree import kill_tree

from .acp import (
    MCP_READY_S,
    MCP_SETTLE_S,
    AcpError,
    AcpRuntime,
    AcpTurn,
    acp_mcp_entry,
    advertised,
    gate_view,
    stderr_summary,
)
from .acp import mcp_tool_name as _mcp_tool_name
from .base import EventSink, ToolGate, TurnSpec
from .office_mcp import SERVER_NAME

__all__ = [
    "MCP_READY_S", "MCP_SETTLE_S", "AcpError", "KiroAcpRuntime", "_Turn", "_mcp_tool_name", "acp_mcp_entry", "advertised",
    "credits_in", "find_kiro_cli", "kill_tree", "shell_type", "stderr_summary",
]  # fmt: skip

# What the last session advertised, for the settings page: {"models": [{"value", "name"}], "efforts": [...], "model": current}
ADVERTISED: dict[str, Any] = {}


class KiroAcpRuntime(AcpRuntime):
    name = "kiro"

    def __init__(
        self, *, cli_path: str | None = None, engine: str = "v3", command: list[str] | None = None, mcp_ready_s: float | None = None
    ) -> None:
        super().__init__(KIRO, cli_path=cli_path, command=command, mcp_ready_s=mcp_ready_s)
        self.engine = engine

    @staticmethod
    def options() -> dict[str, Any]:
        """The models and effort levels the last Kiro session advertised ({} before any session ran)."""
        return dict(ADVERTISED)

    def _argv(self) -> list[str] | None:
        if self.command:
            return list(self.command)
        exe = self.cli_path or find_kiro_cli()
        if not exe:
            return None
        return [exe, "acp", *(["--agent-engine=v3", "--auth-method=cli"] if self.engine == "v3" else [])]

    def _missing(self) -> str:
        return f"{super()._missing()} Hoặc đặt kiro_cli_path trong config.yaml."

    def _turn(self, argv: list[str], spec: TurnSpec, gate: ToolGate, sink: EventSink) -> AcpTurn:
        return _Turn(argv, spec, gate, sink)


class _Turn(AcpTurn):
    set_unadvertised_model = False  # the model asked for went in session/new (_meta.kiro.modelId)

    def __init__(self, argv: list[str], spec: TurnSpec, gate: ToolGate, sink: EventSink) -> None:
        super().__init__(KIRO, argv, spec, gate, sink)
        self.credits = 0.0  # this turn's, from turn_completion
        self.meta_credits = 0.0  # from _kiro.dev/metadata (v2): the latest value of the turn
        self.extensions = {"_kiro.dev/metadata", "_kiro/metadata"}  # notifications that carry usage

    def handlers(self) -> dict[str, Any]:
        return {
            **super().handlers(),
            "_kiro/openExternalUrl": self.on_ignore,  # e.g. an MCP OAuth page: never opened unattended
            "_kiro/terminal/shell_type": self.on_shell_type,
        }

    def _session_extra(self) -> dict[str, Any]:
        model = cli_model(self.spec.model)
        return {"_meta": {"kiro": {"modelId": model}}} if model else {}

    def _remember(self, offered: dict[str, Any]) -> None:
        if offered.get("models") or offered.get("efforts"):
            ADVERTISED.clear()
            ADVERTISED.update(offered)

    def _read_reply(self, reply: dict[str, Any]) -> None:
        self.credits = self.credits or credits_in(reply.get("_meta"))

    def _usage(self) -> Usage:
        return Usage(
            input_tokens=self.tokens.get("input", 0), output_tokens=self.tokens.get("output", 0),
            cache_read_tokens=self.tokens.get("cache_read", 0), cache_write_tokens=self.tokens.get("cache_write", 0),
            credits=round(self.credits or self.meta_credits, 4), model=f"kiro:{self.model}" if self.model else "",
        )  # fmt: skip

    async def on_notification(self, method: str, params: dict[str, Any]) -> None:
        if self.loading:
            return
        if method in self.extensions:  # v2: {"credits": 8.5, "contextUsagePercentage": 12.3}
            found = credits_in(params)
            if found:
                self.meta_credits = found
            return
        await super().on_notification(method, params)

    async def on_update(self, update: dict[str, Any]) -> None:
        if ((update.get("_meta") or {}).get("kiro") or {}).get("replay"):
            return
        if update.get("sessionUpdate") == "session_info_update":
            info = (update.get("_meta") or {}).get("kiro") or {}
            if info.get("kind") == "turn_completion":
                self.credits += credits_in({k: v for k, v in {**update, **info}.items() if k != "_meta"})
            return
        await super().on_update(update)

    def _view(self, call: dict[str, Any], meta: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
        return _gate_view(call, meta)

    def _is_office_tool(self, call: dict[str, Any]) -> bool:
        mcp = ((call.get("_meta") or {}).get("kiro") or {}).get("mcpTool") or {}
        return mcp.get("serverName") == SERVER_NAME or super()._is_office_tool(call)

    async def on_ignore(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def on_shell_type(self, _params: dict[str, Any]) -> dict[str, Any]:
        """Kiro asks a client that runs its terminals which shell they use, while it opens the session, to write
        commands for that shell. Some versions give up on the session when the client does not know the request."""
        return {"shellType": shell_type()}


# ---- helpers ----------------------------------------------------------------------------------------


def shell_type() -> str:
    """The shell `terminal/create` runs a command line in (asyncio.create_subprocess_shell): COMSPEC on Windows,
    /bin/sh elsewhere."""
    if sys.platform == "win32":
        return Path(os.environ.get("COMSPEC") or "cmd.exe").name
    return "sh"


KIRO_TOOL_IDS = {
    "fs_write": "Write", "str_replace": "Edit", "run_command": "Bash", "execute_bash": "Bash", "fs_read": "Read", "read_file": "Read",
}
KIRO_CAPABILITIES = {"fs_write": "Write", "fs_read": "Read", "shell": "Bash"}


def _full_path(root: str, resource: str) -> str:
    """kiro-cli names the file relative to the workspace root; the gate needs the full path. The root decides the path
    style, so a Windows workspace gives a Windows path on any machine."""
    if not root or ntpath.isabs(resource) or posixpath.isabs(resource):
        return resource
    if "\\" in root or ntpath.splitdrive(root)[0]:
        return ntpath.join(root, resource)
    return posixpath.join(root, resource)


def _consent_view(meta: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """The tool, file and command from `_meta.kiro` of a permission request (kiro-cli v3), or None when it does not
    say enough."""
    kiro = (meta or {}).get("kiro") or {}
    consent = kiro.get("consent") or {}
    tool = KIRO_TOOL_IDS.get(str(kiro.get("toolId") or "")) or KIRO_CAPABILITIES.get(str(consent.get("capability") or ""))
    resource = str(consent.get("resource") or "")
    if tool == "Bash":
        command = str(kiro.get("command") or resource)
        return ("Bash", {"command": command}) if command else None
    if tool is None or not resource:
        return None
    path = _full_path(str(consent.get("workspaceRoot") or ""), resource)
    if tool == "Edit":
        return "Edit", {"file_path": path, "old_string": "", "new_string": ""}
    if tool == "Write":
        return "Write", {"file_path": path, "content": ""}
    return "Read", {"file_path": path}


def _gate_view(call: dict[str, Any], meta: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """What a tool call is, in the office's terms (the names the policy and the activity view understand).

    `meta` is the `_meta` of a permission request: kiro-cli v3 sends only a title ("Write File") in the tool call
    and puts the tool, the file and the command there.
    """
    from_consent = _consent_view(meta)
    if from_consent is not None:
        return from_consent
    name, args = gate_view(call)
    if name == "acp_tool":
        return "kiro_tool", args
    return name, args


# ---- what a report charges ------------------------------------------------------------------------


def credits_in(value: Any) -> float:
    """Credits named anywhere in a usage report: a number under a key that says credit, or a {value|amount, unit} whose
    unit is credits. Summed over lists (one entry per request of the turn)."""
    if isinstance(value, list):
        return sum(credits_in(v) for v in value)
    if not isinstance(value, dict):
        return 0.0
    unit = str(value.get("unit") or value.get("unitPlural") or value.get("currency") or "").lower()
    if "credit" in unit:
        amount = next((value[k] for k in ("value", "amount", "usage", "quantity") if isinstance(value.get(k), int | float)), None)
        if amount is not None:
            return float(amount)
    total = 0.0
    for key, item in value.items():
        if isinstance(item, int | float) and not isinstance(item, bool) and "credit" in key.lower():
            total += float(item)
        elif isinstance(item, dict | list):
            total += credits_in(item)
    return total
