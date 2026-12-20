"""Local web UI + JSON API + WebSocket event stream.

Security model (local, single user):
- binds to 127.0.0.1 by default;
- a random token (kept in <data_dir>/secrets/web_token) is exchanged once at /login for an HttpOnly,
  SameSite=Strict cookie, so other sites cannot ride on it (no CSRF) and the token is not in every URL;
- mutating requests need an `X-Requested-With: mimions` header (a second CSRF guard);
- the Host header must be a loopback name (blocks DNS-rebinding), WebSocket Origin must match.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import mimetypes
import secrets
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import OfficeError

from . import intel_api, mcp_api, restart_api, selfimprove_api, team_api, workspace_api

STATIC = Path(__file__).parent / "static"
COOKIE = "ao_session"
LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}

# Windows often maps .js to text/plain in the registry; with nosniff the browser would refuse to run it.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")


def load_or_create_token(settings: Settings) -> str:
    path = settings.data_dir / "secrets" / "web_token"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    return token


# ---- request bodies ---------------------------------------------------------------------------------


class NewMessage(BaseModel):
    body: str


class Answer(BaseModel):
    approved: bool | None = None
    remember: str | None = None  # an "always allow" rule chosen from the card's suggestions
    confirmed: bool | None = None
    answer: str | None = None
    title: str | None = None
    description: str | None = None
    run_now: bool | None = None  # approving an automation also runs it once
    access: str | None = None  # approving project access: "worktree" or "direct"
    note: str | None = None  # a stage gate sent back (or knowledge items dropped: "bỏ 2, 5")
    items: list[dict[str, Any]] | None = None  # proposed tickets: the person's choices and edits per item (SI-24)
    drop: list[int | str] | None = None  # proposed tickets: item numbers left out; a breakdown: task ids left out ("T-3")
    flows: dict[str, str] | None = None  # a breakdown: the flow of each task ("T-1": "task-spec")
    accept: dict[str, str] | None = None  # a document gate: findings accepted as they are (finding id → reason)
    comments: list[dict[str, Any]] | None = None  # a document gate: remarks on single items ({doc, item, text})


def create_app(office: Office, token: str) -> FastAPI:
    app = FastAPI(title="mimions", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    team_api.register(app, office)
    team_api.register_rules(app, office)
    team_api.register_setup(app, office)
    intel_api.register(app, office)
    mcp_api.register(app, office)
    workspace_api.register(app, office)
    selfimprove_api.register(app, office)
    restart_api.register(app, office)

    def authed(request: Request) -> bool:
        return secrets.compare_digest(request.cookies.get(COOKIE, ""), token)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].lower()
        path = request.url.path
        hook = path.startswith(intel_api.HOOKS)  # a code host's delivery: any host, no cookie; its signature is the proof
        if host not in LOOPBACK and not hook:
            return JSONResponse({"error": "forbidden host"}, status_code=403)
        if path.startswith("/api/") and not authed(request):
            return JSONResponse({"error": "not signed in"}, status_code=401)
        # /mcp does its own auth (a personal bearer token, web/mcp_api.py): an IDE sends neither the cookie nor this header.
        if request.method not in ("GET", "HEAD") and path != mcp_api.PATH and not hook and request.headers.get("x-requested-with") != "mimions":
            return JSONResponse({"error": "missing request header"}, status_code=403)
        response = await call_next(request)
        if path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"  # revalidate; index links carry a version anyway
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'"
        )
        return response

    @app.exception_handler(OfficeError)
    async def office_error(_request: Request, exc: OfficeError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.code)

    @app.exception_handler(ValueError)
    async def value_error(_request: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=422)

    # ---- pages -------------------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        """Up and serving (no sign-in, loopback only): what `mimions supervise` waits for after a restart."""
        return {"ok": True}

    @app.get("/login")
    async def login(t: str = "") -> Any:
        if not secrets.compare_digest(t, token):
            return HTMLResponse(_SIGNED_OUT, status_code=401)
        response = RedirectResponse("/team", status_code=303)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=60 * 60 * 24 * 30)
        return response

    @app.get("/team")
    async def team_page(request: Request) -> Any:
        """The team copilot UI (herdr-like: teams and tickets, tabs, split panes, Files/Changes)."""
        if not authed(request):
            return HTMLResponse(_SIGNED_OUT, status_code=401)
        folder = STATIC / "team"
        version = str(int(max((folder / f).stat().st_mtime for f in ("team.js", "team.css"))))
        html = (folder / "index.html").read_text(encoding="utf-8").replace("{{v}}", version)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/")
    async def index() -> Any:
        return RedirectResponse("/team", status_code=303)

    # ---- what the team UI reads and posts --------------------------------------------------------------

    @app.get("/api/tickets/{key}")
    async def ticket(key: str) -> dict[str, Any]:
        t = await office.tickets.get(key)
        children = await office.tickets.list(parent_id=t.id)
        root = await office.tickets.root_of(t.id)
        room = await office.db.fetchone(
            "SELECT id FROM conversations WHERE ticket_id = ? AND kind = 'group' AND archived = 0", (root.id,)
        )
        parent = await office.tickets.get(t.parent_id) if t.parent_id else None
        return {
            "ticket": t.model_dump(),
            "parent": parent.model_dump() if parent else None,
            "root": root.model_dump() if root.id != t.id else None,
            "meeting_room": room["id"] if room else None,
            "comments": [c.model_dump() for c in await office.tickets.comments(t.id, limit=500)],
            "documents": [d.model_dump() for d in await office.tickets.list_documents(t.id)],
            "children": [c.model_dump() for c in children],
            "blockers": await office.tickets.open_blockers(t.id),
            "links": await office.links.view(t),
            "work_products": await office.tickets.work_products(t.id),
            "runs": [r.model_dump() for r in await office.runs.for_ticket(t.id)],
            "pending": [i.model_dump() for i in await office.interactions.pending(ticket_id=t.id)],
            "usage": await office.runs.usage_summary(ticket_ids=[t.id, *[c.id for c in children]]),
        }

    @app.post("/api/conversations/{conv_id}/messages")
    async def post_message(conv_id: str, body: NewMessage) -> dict[str, Any]:
        text = body.body.strip()
        if not text:
            raise HTTPException(422, "empty message")
        msg = await office.post_user_message(conv_id, text[:20000])
        office.scheduler.kick()
        return msg.model_dump()

    @app.post("/api/interactions/{interaction_id}/answer")
    async def answer(interaction_id: str, body: Answer, request: Request) -> dict[str, Any]:
        response = body.model_dump(exclude_none=True)
        if not response:
            raise HTTPException(422, "empty answer")
        # the person picked in the sidebar ("Tôi là …"): a convenience on one shared login, not authentication
        resolved = await office.answer(interaction_id, response, by=await team_api.acting_user(request, office))
        office.scheduler.kick()
        return resolved.model_dump()

    # ---- live events -------------------------------------------------------------------------

    @app.websocket("/api/ws")
    async def ws(socket: WebSocket) -> None:
        host = socket.headers.get("host", "")
        origin = socket.headers.get("origin", "")
        if not secrets.compare_digest(socket.cookies.get(COOKIE, ""), token) or origin not in (f"http://{host}", f"https://{host}"):
            await socket.close(code=4401)
            return
        await socket.accept()
        async with office.bus.subscribe() as queue:

            async def pump() -> None:
                while True:
                    event = await queue.get()
                    await socket.send_text(json.dumps({"kind": event.kind, "data": event.data, "ts": event.ts}, default=str, ensure_ascii=False))

            async def drain() -> None:
                while True:
                    await socket.receive_text()

            tasks = [asyncio.create_task(pump()), asyncio.create_task(drain())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            except WebSocketDisconnect:
                pass
            finally:
                for task in tasks:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, Exception):
                        await task

    return app


_SIGNED_OUT = """<!doctype html><html lang="vi"><meta charset="utf-8"><title>mimions</title>
<body style="font-family:system-ui;max-width:32rem;margin:15vh auto;padding:0 1rem;color:#333">
<h2>Chưa đăng nhập</h2>
<p>Mở đường link đăng nhập được in trong terminal khi chạy <code>mimions serve</code>.</p>
</body></html>"""
