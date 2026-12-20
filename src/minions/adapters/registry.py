"""Which adapters exist and how one is built from a connection.

Built-in adapters and plugins register the same way: a name → a class. Built-ins are named here by import path (loaded
on first use, so a missing optional dependency of one adapter never breaks the others); plugins come from the entry
point group `minions.adapters`.
"""

from __future__ import annotations

import importlib
from importlib import metadata
from typing import Any

from pydantic import BaseModel, ValidationError

from minions.ports.connection import Capability, ConnectionSpec, ConnectorError

BUILTIN = {
    "jira_cloud": "minions.adapters.atlassian.jira_cloud:JiraCloud",
    "confluence_cloud": "minions.adapters.atlassian.confluence_cloud:ConfluenceCloud",
    "bitbucket_cloud": "minions.adapters.bitbucket_cloud:BitbucketCloud",
    "bitbucket_server": "minions.adapters.bitbucket_server:BitbucketServer",
    "github": "minions.adapters.github:GitHub",
    # generic: an outside system connected by configuration only
    "http": "minions.adapters.generic.http:GenericHttp",
    "mcp": "minions.adapters.generic.mcp:GenericMcp",
    "command": "minions.adapters.generic.command:GenericCommand",
    # a model provider over the OpenAI Chat Completions API: its id prefixes the model chain (AO-69)
    "openai_compatible": "minions.adapters.openai_compatible:OpenAICompatible",
}
ENTRY_POINT_GROUP = "minions.adapters"

_extra: dict[str, type] = {}  # registered at run time (tests, embedding)


def register(name: str, cls: type) -> None:
    _extra[name] = cls


def unregister(name: str) -> None:
    _extra.pop(name, None)


def names() -> list[str]:
    found = set(BUILTIN) | set(_extra)
    found |= {ep.name for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}
    return sorted(found)


def adapter_class(name: str) -> type:
    if name in _extra:
        return _extra[name]
    for ep in metadata.entry_points(group=ENTRY_POINT_GROUP):
        if ep.name == name:
            return ep.load()
    target = BUILTIN.get(name)
    if target is None:
        raise ConnectorError("invalid", f"không có adapter tên '{name}'. Có: {', '.join(names())}")
    module, _, attr = target.partition(":")
    try:
        return getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise ConnectorError("invalid", f"adapter '{name}' không nạp được: {exc}") from exc


def _optional_secrets(cls: type) -> set[str]:
    return set(getattr(cls, "optional_secret_fields", ())) | {"webhook_secret"}


def describe(name: str) -> dict[str, Any]:
    """What the settings page needs to draw one adapter: title, capabilities, the config form, the secret fields."""
    cls = adapter_class(name)
    schema: type[BaseModel] = cls.config_schema
    secret_fields = list(getattr(cls, "secret_fields", ()))
    optional = _optional_secrets(cls)
    return {
        "name": name,
        "title": getattr(cls, "title", name),
        "capabilities": sorted(str(c) for c in cls.capabilities),
        "config_schema": schema.model_json_schema(),
        "secret_fields": secret_fields,
        "optional_secret_fields": [f for f in secret_fields if f in optional],  # a connection works without these
        "required_scopes": {str(k): v for k, v in getattr(cls, "required_scopes", {}).items()},
    }


def validate(spec: ConnectionSpec) -> BaseModel:
    """The adapter's config model for this connection. Raises ConnectorError("invalid") naming every bad field."""
    cls = adapter_class(spec.use)
    schema: type[BaseModel] = cls.config_schema
    values = dict(spec.config)
    if "write" in schema.model_fields:
        values["write"] = spec.write  # one switch, on the connection
    try:
        return schema.model_validate(values)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'config'}: {e['msg']}" for e in exc.errors())
        raise ConnectorError("invalid", f"cấu hình của kết nối '{spec.id}' ({spec.use}) không hợp lệ: {problems}") from exc


def build(spec: ConnectionSpec, secret: dict[str, str], *, transport: Any = None) -> Any:
    cls = adapter_class(spec.use)
    config = validate(spec)
    optional = _optional_secrets(cls)
    missing = [f for f in getattr(cls, "secret_fields", ()) if f not in optional and not secret.get(f)]
    if missing:
        raise ConnectorError("unconfigured", f"kết nối '{spec.id}' thiếu bí mật: {', '.join(missing)}")
    return cls(config, secret, transport=transport) if transport is not None else cls(config, secret)


def capabilities(name: str) -> frozenset[Capability]:
    return frozenset(adapter_class(name).capabilities)
