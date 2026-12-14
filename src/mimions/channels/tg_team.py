"""Team mode on Telegram: who is pressing a button or writing (their Telegram name) and the commands that steer a
ticket from its topic (/task, /status, /pause, /resume, /retry, /stop, /steer, /merged, /assume, /wait).

Anyone in the bound group may act and approve; what they did is recorded under their Telegram name.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from mimions.domain.errors import Conflict, NotFound, OfficeError
from mimions.domain.team import LOCAL_OWNER_ID

from . import tg_format as fmt

if TYPE_CHECKING:
    from .telegram import TelegramBridge

TEAM_COMMANDS = [
    ("task", "Tạo việc cho AI: /task [code|research|doc|automation] tiêu đề"),
    ("status", "Trong topic ticket: AI đang ở đâu, đang làm gì"),
    ("steer", "Trong topic ticket: chỉ dẫn thêm cho AI"),
    ("pause", "Trong topic ticket: tạm dừng AI"),
    ("resume", "Trong topic ticket: cho AI làm tiếp"),
    ("retry", "Trong topic ticket: làm lại giai đoạn hiện tại"),
    ("merged", "Trong topic ticket: báo PR đã merge"),
    ("rules", "Rule của team bạn (đang áp dụng và chờ duyệt)"),
    ("rule", "Đề xuất rule: /rule Tiêu đề: nội dung"),
    ("approve", "Duyệt rule: /approve R-12"),
]
TEMPLATES = ("code", "research", "doc", "automation")
TEAM_HELP = (
    "👥 <b>Làm việc cùng AI</b>\n"
    "• /task code Tên việc — tạo việc, AI tìm hiểu rồi hỏi lại khi cần.\n"
    "• Mỗi việc có một topic riêng: nhắn trong đó là AI nghe; thẻ ✋ là cổng duyệt, ai cũng duyệt được.\n"
    "• Trong topic: /status · /steer chỉ dẫn · /pause · /resume · /retry · /merged."
)


class TeamCommands:
    def __init__(self, bridge: TelegramBridge) -> None:
        self.bridge = bridge
        self.office = bridge.office

    # ---- identity -------------------------------------------------------------------------------------

    @staticmethod
    def who(sender: dict[str, Any] | None) -> str:
        """The acting person: their Telegram name (first + last name, else @username). Nobody needs registering."""
        sender = sender or {}
        name = " ".join(str(sender.get(k) or "").strip() for k in ("first_name", "last_name")).strip()
        if not name and sender.get("username"):
            name = "@" + str(sender["username"])
        return (name or (f"Telegram {sender['id']}" if sender.get("id") else LOCAL_OWNER_ID))[:60]

    # ---- commands -----------------------------------------------------------------------------------

    async def command(self, command: str, args: str, msg: dict[str, Any], thread: int | None) -> bool:
        """Handle a team command; False when it is not one of ours."""
        name = command.lstrip("/")
        if name not in {c for c, _ in TEAM_COMMANDS}:
            return False
        who = self.who(msg.get("from"))
        try:
            if name == "task":
                await self._task(who, args, thread)
            elif name in ("rules", "rule", "approve"):
                await self._rules(name, who, args, thread)
            else:
                await self._ticket_command(name, who, args, thread)
        except OfficeError as exc:
            await self.bridge.send(thread, f"<i>Không thực hiện được: {fmt.esc(exc)}</i>")
        return True

    async def _task(self, who: str, args: str, thread: int | None) -> None:
        parts = args.split(maxsplit=1)
        template = "code"
        if parts and parts[0].lower() in TEMPLATES:
            template, args = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
        title = args.strip()
        if not title:
            raise OfficeError("Cách dùng: /task [code|research|doc|automation] tiêu đề việc")
        ticket = await self.office.tickets.create(title[:200], description=title, created_by=who)
        ticket = await self.office.stages.start(ticket.id, template=template, by=who, owner_user_id=who)
        conv = ticket.origin_conversation_id
        topic = await self.bridge.topic_for(conv) if conv else None
        await self.bridge.send(thread, f"🎫 Đã tạo <b>{fmt.esc(ticket.key)}</b> · {fmt.esc(ticket.title)} — trao đổi trong topic riêng của việc này.")
        if topic:
            await self.bridge.send(topic, f"🎫 <b>{fmt.esc(ticket.key)} · {fmt.esc(ticket.title)}</b>\nQuy trình: {fmt.esc(template)}. Nhắn ở đây là AI nghe.\n" + TEAM_HELP)
        self.office.scheduler.kick()

    async def _rules(self, name: str, who: str, args: str, thread: int | None) -> None:
        office = self.office
        team_id = await office.teams.default_team_id()
        scope = f"team:{team_id}" if team_id else "global"
        if name == "approve":
            rule = await office.rules.approve(args.strip().upper(), by=who)
            await self.bridge.send(thread, f"✅ {fmt.esc(rule.id)} đang áp dụng: {fmt.esc(rule.title)}")
            return
        if name == "rule":
            title, _, body = args.partition(":")
            if not title.strip() or not body.strip():
                raise OfficeError("Cách dùng: /rule Tiêu đề: nội dung (vd. /rule Test Java: dùng JUnit 5 + AssertJ)")
            rule = await office.rules.propose(title=title, body=body, kind="guideline", scope=scope, by=who, activate=True)
            state = "đang áp dụng" if rule.status.value == "active" else "chờ duyệt (/approve " + rule.id + ")"
            await self.bridge.send(thread, f"📏 {fmt.esc(rule.id)} · {fmt.esc(rule.title)} — {fmt.esc(state)}")
            return
        scopes = ["global"] + ([scope] if team_id else [])
        lines = ["📏 <b>Rules</b>"]
        for s in scopes:
            for rule in await office.rules.list(scope=s):
                if rule.status.value == "disabled":
                    continue
                mark = "✅" if rule.status.value == "active" else "📝"
                lines.append(f"{mark} <b>{fmt.esc(rule.id)}</b> [{fmt.esc(rule.kind.value)} · {fmt.esc(s.split(':')[0])} · {fmt.esc(rule.stage)}] {fmt.esc(rule.title)}")
        if len(lines) == 1:
            lines.append("Chưa có rule. Đề xuất: /rule Tiêu đề: nội dung")
        await self.bridge.send(thread, "\n".join(lines))

    async def ticket_of_thread(self, thread: int | None) -> Any:
        conv_id = await self.bridge._conversation_of(thread)
        if conv_id is None:
            return None
        conv = await self.office.chat.get(conv_id)
        if not conv.ticket_id:
            return None
        with contextlib.suppress(NotFound):
            return await self.office.tickets.get(conv.ticket_id)
        return None

    async def _ticket_command(self, name: str, who: str, args: str, thread: int | None) -> None:
        ticket = await self.ticket_of_thread(thread)
        if ticket is None or not ticket.stage:
            raise OfficeError("Lệnh này dùng trong topic của một việc (ticket)")
        stages = self.office.stages
        if name == "status":
            await self.bridge.send(thread, await self.status_text(ticket.id, viewer=who))
            return
        if name == "pause":
            await stages.pause(ticket.id, by=who)
        elif name == "resume":
            await stages.resume(ticket.id, by=who)
        elif name == "retry":
            await stages.retry(ticket.id, by=who)
        elif name == "steer":
            await stages.steer(ticket.id, args, by=who)
        elif name == "merged":
            await stages.external_passed(ticket.id, "merge", by=who, note=args.strip() or "PR đã merge")
        await self.bridge.send(thread, f"<i>{fmt.esc(name)}: đã ghi nhận.</i>")
        self.office.scheduler.kick()

    async def status_text(self, ticket_id: int, *, viewer: str | None = None) -> str:
        st = await self.office.stages.status(ticket_id, viewer=viewer)
        lines = [f"📍 <b>{fmt.esc(st['ticket'])}</b> · {fmt.esc(st['title'])}", f"Giai đoạn: <b>{fmt.esc(st['stage_title'])}</b> (lần {st['attempt']}) · {fmt.esc(st['status_label'])}"]
        if st["who"]:
            lines.append("Đang chờ: " + fmt.esc(", ".join(st["who"])))
        steps = st["steps"]
        if steps:
            lines.append(f"Các bước {st['steps_done']}/{len(steps)}:")
            lines += [("☑" if s["done"] else "☐") + " " + fmt.esc(s["text"]) for s in steps]
        if st["run_id"]:
            last = await self.office.runs.last_activity(st["run_id"])
            if last:
                lines.append("Đang: " + fmt.esc(last["title"]))
        usage = st["usage"] or {}
        tokens = sum(int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"))
        if tokens:
            lines.append(f"<i>Giai đoạn này: {tokens / 1000:.1f}k tok</i>")
        if st["pr_url"]:
            lines.append(f"PR: {fmt.esc(st['pr_url'])}")
        return "\n".join(lines)

    # ---- buttons on progress cards ----------------------------------------------------------------------

    async def button(self, data: str, sender: dict[str, Any], thread: int | None) -> str:
        """Callback "t:<ticket id>:<action>" from a progress card."""
        _prefix, ticket_id, action = data.split(":", 2)
        who = self.who(sender)
        stages = self.office.stages
        if action == "pause":
            await stages.pause(int(ticket_id), by=who)
            return "Đã tạm dừng"
        if action == "resume":
            await stages.resume(int(ticket_id), by=who)
            return "Đã cho làm tiếp"
        if action == "status":
            await self.bridge.send(thread, await self.status_text(int(ticket_id), viewer=who))
            return "Đã gửi trạng thái"
        raise Conflict(f"không rõ thao tác {action}")
