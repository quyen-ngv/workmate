"""JSON API of the office improving its own code (services/selfimprove.py): its state, and a review on demand."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from mimions.app import Office


def register(app: FastAPI, office: Office) -> None:
    @app.get("/api/self-improve")
    async def self_improve_status() -> dict[str, Any]:
        return await office.self_improve.status()

    @app.post("/api/self-improve/review")
    async def self_improve_review() -> dict[str, Any]:
        ticket = await office.self_improve.review("soi lại theo yêu cầu", manual=True)
        return {"ticket": ticket.key if ticket else None}
