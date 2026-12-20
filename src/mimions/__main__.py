"""Command line: `uv run mimions <command>` (or `uv run py -m mimions …`)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from mimions import cli_connections, cli_team
from mimions.app import Office
from mimions.config import load_settings, write_default_config
from mimions.domain.errors import OfficeError

Command = Callable[[Office, argparse.Namespace], Awaitable[None]]

HARD_EXIT_S = 30.0  # closing the office takes this long at most, then the process exits anyway (Owner, AO-86 Q3)


def out(text: str = "") -> None:
    print(text, flush=True)


# ---- setup -----------------------------------------------------------------------------------


async def cmd_init(office: Office, _args: argparse.Namespace) -> None:
    from mimions.cli_team import advice, detect_environment, save_environment

    write_default_config(office.settings)
    await office.install_default_skills()
    ai = await office.ensure_ai()
    out(f"Office ready at {office.settings.data_dir}")
    out(f"AI engineer: {ai.name}")
    env = detect_environment()
    save_environment(office, env)
    for tip in advice(env):
        out(f"• {tip}")


async def cmd_workspaces(office: Office, args: argparse.Namespace) -> None:
    days = office.settings.workspace_keep_days if args.days is None else args.days
    for line in await office.workspace_care.sweep(days, dry_run=args.dry_run):
        out(line)


async def cmd_serve(office: Office, args: argparse.Namespace) -> None:
    """Run the office with the web UI (scheduler + notifier + HTTP in one process)."""
    import webbrowser

    import uvicorn

    from mimions.web.server import create_app, load_or_create_token

    settings = office.settings
    write_default_config(settings)
    await office.install_default_skills()  # standard skills new in this version; existing ones are never overwritten
    if args.token_env:
        # a temporary office (UI screenshots, SI-23): the token comes from the caller and is never written to disk
        token = os.environ.get(args.token_env, "").strip()
        if len(token) < 32:
            raise OfficeError(f"Biến môi trường {args.token_env} cần chứa token dài ít nhất 32 ký tự")
    else:
        token = load_or_create_token(settings)
    await office.ensure_ai()  # the AI engineer exists from the first start (no separate init needed)
    await office.start(schedule=not args.view_only)  # --view-only: look around without the AI running
    if args.view_only:
        out("Chế độ chỉ xem: AI không chạy việc nào.")
    from mimions.channels.telegram import load_token

    bot_token = load_token(settings)
    if bot_token:
        await office.start_telegram(bot_token)
        out("Telegram: đang chạy" + ("" if office.telegram.chat_id else " — thêm bot vào group có bật Topics rồi nhắn /start"))
    host, port = args.host or settings.web_host, args.port or settings.web_port
    server = uvicorn.Server(uvicorn.Config(create_app(office, token), host=host, port=port, log_level="warning", ws_ping_interval=20))
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/login?t={token}"
    out(f"Mimions đang chạy: {url.replace(token, f'${args.token_env}') if args.token_env else url}")
    out("(link chứa mã đăng nhập — đừng chia sẻ; Ctrl+C để dừng)")
    if not args.no_browser:
        webbrowser.open(url)

    async def stop_when_asked() -> None:
        await office.exit_requested.wait()  # self-improvement: restart on the new code (`mimions supervise`)
        server.should_exit = True

    watcher = asyncio.create_task(stop_when_asked())
    try:
        await server.serve()
    finally:
        watcher.cancel()


def cmd_restart(args: argparse.Namespace) -> int:
    """Ask the running office to restart (AO-41): --graceful waits for the runs in progress, without it they are cut.
    Talks to the office's web API on the loopback port with the sign-in token of the data dir; opens no database."""
    import httpx

    from mimions.web.server import COOKIE

    settings = load_settings(Path(args.home) if args.home else None)
    port = args.port or settings.web_port
    try:
        token = (settings.data_dir / "secrets" / "web_token").read_text(encoding="utf-8").strip()
    except OSError:
        out(f"error: office không chạy (chưa có {settings.data_dir / 'secrets' / 'web_token'})")
        return 1
    try:
        response = httpx.post(
            f"http://127.0.0.1:{port}/api/restart", json={"mode": "graceful" if args.graceful else "now"},
            cookies={COOKIE: token}, headers={"X-Requested-With": "mimions"}, timeout=30,
        )
    except httpx.HTTPError:
        out(f"error: office không chạy (không có office nào nghe ở cổng {port})")
        return 1
    data = response.json()
    if response.status_code != 200:
        out(f"error: {data.get('error') or data.get('detail') or response.status_code}")
        return 1
    if not args.graceful:
        out("Office đang khởi động lại ngay; lượt bị cắt sẽ làm tiếp từ điểm dừng.")
    elif data["waiting"]:
        out(f"Chờ {data['waiting']} lượt xong để khởi động lại")
    else:
        out("Không còn lượt nào: khởi động lại ngay")
    return 0


async def cmd_telegram(office: Office, args: argparse.Namespace) -> None:
    """Save, check or remove the Telegram bot token (secrets/telegram_token)."""
    from mimions.channels.telegram import TOKEN_RE, BotApi, TelegramError, load_token, token_path

    path = token_path(office.settings)
    if args.off:
        path.unlink(missing_ok=True)
        out("Đã tắt Telegram (xoá token). Khởi động lại `mimions serve` để áp dụng.")
        return
    token = (args.token or "").strip() or load_token(office.settings)
    if not token:
        out("Chưa có token. Tạo bot với @BotFather rồi chạy: mimions telegram <token>")
        return
    if not TOKEN_RE.match(token):
        raise OfficeError("Token không đúng dạng 123456789:AA… (lấy từ @BotFather)")
    api = BotApi(token)
    try:
        me = await api.call("getMe")
    except TelegramError as exc:
        raise OfficeError(f"Telegram từ chối token: {exc}") from None
    finally:
        await api.close()
    if args.token:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token, encoding="utf-8")
        out(f"Đã lưu token của bot @{me.get('username')}.")
    else:
        out(f"Bot @{me.get('username')} hoạt động.")
    row = await office.db.fetchone("SELECT value FROM telegram_state WHERE key = 'chat_id'")
    if row:
        out(f"Đang gắn với group {row['value']}.")
    else:
        out("Bước tiếp: tạo group Telegram, bật Topics, thêm bot làm admin (quyền quản lý topic), "
            "chạy `mimions serve` rồi nhắn /start trong group.")
    if not me.get("can_read_all_group_messages"):
        out("Lưu ý: bot phải là admin của group để đọc được mọi tin nhắn (hoặc tắt privacy mode bằng /setprivacy ở @BotFather).")


async def cmd_skills(office: Office, args: argparse.Namespace) -> None:
    """Skills the AI wrote: usage, stale and archived ones; restore and pin."""
    from mimions.domain.knowledge import SkillRef, SkillScope

    skills = office.skills
    if args.action != "list" and not args.name:
        raise OfficeError("Cần tên skill: mimions skills " + args.action + " <tên>")
    ref = SkillRef(scope=SkillScope.ACTOR, owner=args.owner or office.settings.ai_name, name=getattr(args, "name", "") or "-")
    if args.action == "list":
        rows = skills.list() + skills.archived()
        if not rows:
            out("Chưa có skill nào.")
        for s in rows:
            own = f"/{s.ref.owner}" if s.ref.owner else ""
            if s.state == "archived":
                state, last = "đã lưu trữ", f"lưu trữ {s.archived_at[:10]}"
            else:
                state = {"active": "đang dùng", "stale": f"cũ {s.idle_days} ngày"}[s.state] + (" · ghim" if s.pinned else "")
                last = f"dùng lần cuối {skills.last_used_at(s.ref) or '-'}"
            out(f"{s.ref.scope.value}{own} · {s.ref.name} · {state} · {s.view_count} lượt đọc · {last}")
    elif args.action == "restore":
        skill = await skills.restore(ref, author="user")
        out(f"Đã khôi phục skill '{skill.ref.name}' của {skill.ref.owner}.")
    else:
        pinned = args.action == "pin"
        await skills.pin(ref, pinned)
        out(f"Đã {'ghim' if pinned else 'bỏ ghim'} skill '{ref.name}'.")


async def cmd_pack(office: Office, args: argparse.Namespace) -> None:
    """Check a standard pack before using it: is it valid, and what would it say about documents that already exist."""
    from mimions.doccore import PackError, load_default, load_pack, parse, run_rules

    try:
        pack = load_pack(Path(args.path)) if args.path else load_default()
    except PackError as exc:
        out(f"Pack không hợp lệ ({len(exc.problems)} lỗi):")
        for problem in exc.problems:
            out(f"  - {problem}")
        raise SystemExit(1) from None
    out(f"Pack '{pack.name}' v{pack.version} hợp lệ: {len(pack.doc_types)} loại tài liệu, {len(pack.item_kinds)} loại mục, {len(pack.rules)} luật, "
        f"luồng: {', '.join(pack.flows)}.")
    if not args.against:
        return
    ticket = await office.tickets.get(args.against)
    ds = await office.docs.docset(ticket)
    docs = {}
    for key, (ticket_id, stored_key) in ds.stored.items():
        doctype = stored_key.split(".", 1)[0]
        doc = await office.tickets.get_document(ticket_id, stored_key)
        if doc is not None and doctype in pack.doc_types:
            docs[key] = parse(doc.body, doctype, pack)
    findings = run_rules(pack, docs, None, None, None, only_docs={k for k in ds.own if k in docs})
    errors = [f for f in findings if f.severity == "error"]
    out(f"Trên tài liệu của {ticket.key} ({len(docs)} tài liệu): {len(errors)} lỗi, {len(findings) - len(errors)} cảnh báo "
        "(chưa kiểm nguồn và baseline: hai thứ đó không phụ thuộc pack).")
    for f in findings:
        out(f"  - [{'LỖI' if f.severity == 'error' else 'cảnh báo'}] {f.rule} · {f.doc}{' · ' + f.item if f.item else ''}: {f.message}")
    if errors:
        raise SystemExit(2)


async def cmd_mcp_token(office: Office, args: argparse.Namespace) -> None:
    """A personal token for a developer's IDE to reach the office as an MCP server. The value is shown here only."""
    row, token = await office.mcp_tokens.create(args.user, args.name)
    out(f"Token MCP '{row.name}' của {row.user_id} (chỉ hiện một lần, hãy lưu lại):")
    out(token)
    if not office.settings.mcp_server:
        out("Lưu ý: MCP server đang tắt. Bật bằng `mcp_server: true` trong config.yaml rồi chạy lại `mimions serve`.")


async def cmd_index(office: Office, args: argparse.Namespace) -> None:
    """Upkeep of the code index file: `vacuum` gives the pages of deleted rows back to the disk. It runs beside a
    running office; when the office keeps index.db locked longer than --busy-timeout it stops with an error."""
    import sqlite3

    from mimions.codeintel.store import IndexStore

    path = office.settings.data_dir / "index.db"
    if not path.exists():
        out(f"Chưa có chỉ mục ({path}): không có gì để dọn.")
        return
    store = IndexStore(path, busy_timeout_s=args.busy_timeout)
    try:
        before = store.size()
        await asyncio.to_thread(store.vacuum)
        after = store.size()
    except sqlite3.OperationalError as exc:
        out(f"Không dọn được {path}: {exc} (office đang ghi chỉ mục; thử lại sau khi lượt lập chỉ mục xong).")
        raise SystemExit(1) from None
    finally:
        store.close()
    out(f"Đã dọn {path}: {before / 1e6:.1f} MB → {after / 1e6:.1f} MB.")


# ---- entry -----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mimions", description="An office of AI actors working through tickets.")
    parser.add_argument("--home", help="data directory (default ~/.mimions or $MIMIONS_HOME)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the data dir, config and the AI engineer").set_defaults(fn=cmd_init)

    p = sub.add_parser("pack", help="check a document standard pack (and what it would say about a ticket's documents)")
    p.add_argument("path", nargs="?", help="folder with pack.yaml (default: the built-in pack)")
    p.add_argument("--against", help="a ticket key: run the pack's rules on its documents")
    p.set_defaults(fn=cmd_pack)

    p = sub.add_parser("skills", help="skills the AI wrote: list (usage, stale, archived), restore, pin, unpin")
    p.add_argument("action", choices=["list", "restore", "pin", "unpin"])
    p.add_argument("name", nargs="?", help="the skill's name (restore, pin, unpin)")
    p.add_argument("--owner", help="the AI that owns it (default: the office's AI engineer)")
    p.set_defaults(fn=cmd_skills)

    p = sub.add_parser("mcp-token", help="create a personal token for the read-only MCP server (/mcp); it is printed once")
    p.add_argument("user", help="the name of the person the token is for")
    p.add_argument("--name", default="", help="what the token is for, e.g. the IDE or the machine")
    p.set_defaults(fn=cmd_mcp_token)

    p = sub.add_parser("telegram", help="connect a Telegram bot: mimions telegram <token from @BotFather>")
    p.add_argument("token", nargs="?")
    p.add_argument("--off", action="store_true", help="remove the token")
    p.set_defaults(fn=cmd_telegram)

    p = sub.add_parser("index", help="upkeep of the code index: vacuum (checkpoint + VACUUM of index.db, size before and after)")
    p.add_argument("action", choices=["vacuum"])
    p.add_argument("--busy-timeout", type=float, default=5.0, help="seconds to wait while the office holds index.db (default 5)")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("workspaces", help="clean: remove the worktrees of done / cancelled tickets older than --days")
    p.add_argument("action", choices=["clean"])
    p.add_argument("--days", type=float, help="age in days since the ticket closed (default: workspace_keep_days of the config)")
    p.add_argument("--dry-run", action="store_true", help="only list what would be removed")
    p.set_defaults(fn=cmd_workspaces)

    cli_connections.register(sub)
    cli_team.register(sub)

    p = sub.add_parser("serve", help="run the office with the web UI")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--view-only", action="store_true", help="web UI only: the scheduler does not start, the AI runs nothing")
    p.add_argument("--token-env", metavar="NAME", help="take the sign-in token from this environment variable (not saved to disk)")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("supervise", help="run `serve` and keep it running: restart it on new code (self-improvement) or after a crash, "
                                         "roll back a version that does not start")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(fn=None)

    p = sub.add_parser("restart", help="restart the office running under `mimions supervise`: --graceful waits for the runs in progress, "
                                       "without it they are cut and pick up where they stopped")
    p.add_argument("--graceful", action="store_true", help="no new ticket run starts; restart once the runs in progress end")
    p.add_argument("--port", type=int, help="the office's web port (default web_port of the config)")
    p.set_defaults(fn=None)

    p = sub.add_parser("eval", help="run eval cases, each in a temporary office (not the data directory, no Telegram), and print "
                                    "a table: passed, USD, seconds, check rounds")
    p.add_argument("cases", nargs="*", default=["evals/cases"], help="case files or folders of them (default: evals/cases)")
    p.add_argument("--verify", action="store_true", help="only check the cases, without the AI: hidden tests fail at the base "
                                                         "commit and pass at the fix")
    p.add_argument("--model", default="sonnet", help="the model the cases run with (default: sonnet)")
    p.set_defaults(fn=None)
    return parser


async def cmd_eval(args: argparse.Namespace) -> int:
    """`mimions eval`: never opens the data directory; every case gets its own temporary office."""
    from mimions.domain.evalcase import EvalCaseError, case_files, format_table
    from mimions.evals import EvalConfig, EvalRunner

    logging.getLogger("mimions.evals").setLevel(logging.INFO)  # one line per case while a long run goes on
    runner = EvalRunner(EvalConfig(model=args.model))
    paths = case_files([Path(p) for p in args.cases])
    try:
        if args.verify:
            reports = await runner.verify_files(paths)
            for report in reports:
                out(f"{report.case}: {'hợp lệ' if report.ok else 'KHÔNG hợp lệ — ' + report.reason}")
            return 0 if all(report.ok for report in reports) else 1
        results = await runner.run_files(paths)
    except EvalCaseError as exc:
        out(f"error: {exc}")
        return 1
    out(format_table(results))
    return 0


async def _main(args: argparse.Namespace) -> int:
    from pathlib import Path

    office = Office(load_settings(Path(args.home) if args.home else None))
    await office.open()
    try:
        await args.fn(office, args)
        return office.exit_code
    except OfficeError as exc:
        out(f"error: {exc}")
        return 1
    finally:
        await office.close(hard_exit_s=HARD_EXIT_S)


def main() -> None:
    with contextlib.suppress(AttributeError):
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args()
    if args.command == "supervise":
        from mimions.supervise import supervise

        sys.exit(supervise(args))
    if args.command == "restart":
        sys.exit(cmd_restart(args))
    if args.command == "eval":
        sys.exit(asyncio.run(cmd_eval(args)))
    try:
        sys.exit(asyncio.run(_main(args)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
