"""JSON API of "Khởi động lại khi rảnh" (services/restart.py): the page's Settings and status line, and `minions restart`."""

from __future__ import annotations

from typing import Any, Literal

import yaml
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from minions.app import Office


class RestartBody(BaseModel):
    mode: Literal["graceful", "now"] = "graceful"


class RestartSetup(BaseModel):
    wait_min: float


def register(app: FastAPI, office: Office) -> None:
    @app.get("/api/restart")
    async def restart_status() -> dict[str, Any]:
        return office.restart.status()

    @app.post("/api/restart")
    async def restart_request(body: RestartBody) -> dict[str, Any]:
        return await office.restart.request(graceful=body.mode == "graceful")

    @app.post("/api/restart/extend")
    async def restart_extend() -> dict[str, Any]:
        return await office.restart.extend()

    @app.delete("/api/restart")
    async def restart_cancel() -> dict[str, Any]:
        return await office.restart.cancel()

    @app.post("/api/setup/restart")
    async def setup_restart(body: RestartSetup) -> dict[str, Any]:
        """How long a graceful restart waits for the runs in progress before it asks a person."""
        if body.wait_min <= 0:
            raise HTTPException(422, "Thời gian chờ phải lớn hơn 0 phút")
        settings = office.settings
        before = settings.restart_wait_min
        settings.restart_wait_min = body.wait_min
        path = settings.config_path
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
        data["restart_wait_min"] = body.wait_min
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        await office.audit.record("setup:restart", "changed", target="office", detail={"from": before, "to": body.wait_min})
        return {"ok": True, "wait_min": body.wait_min}
