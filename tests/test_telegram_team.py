"""Team mode on Telegram: nobody registers, anyone in the group acts under their Telegram name, tickets get their own topic."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from minions.app import Office
from minions.channels.telegram import TelegramBridge
from minions.config import Settings
from minions.domain.work import InteractionKind

from .fakes import FakeRuntime
from .seed import seed_db
from .test_telegram import GROUP, FakeBot

LAN, MINH, STRANGER = 111, 222, 999
NAMES = {LAN: {"first_name": "Lan"}, MINH: {"first_name": "Minh", "last_name": "Trần"}, STRANGER: {"username": "bao_ngo"}}


def msg(text: str, sender: int, thread: int | None = None, *, reply_to: dict[str, Any] | None = None) -> dict[str, Any]:
    m: dict[str, Any] = {
        "message_id": 9000 + sender,
        "from": {"id": sender, "is_bot": False, **NAMES.get(sender, {"first_name": str(sender)})},
        "chat": {"id": GROUP, "type": "supergroup", "is_forum": True},
        "text": text,
    }
    if thread:
        m.update(message_thread_id=thread, is_topic_message=True)
    if reply_to:
        m["reply_to_message"] = reply_to
    return {"update_id": 1, "message": m}


def press(data: str, sender: int, thread: int | None = None) -> dict[str, Any]:
    return {
        "update_id": 2,
        "callback_query": {"id": f"cb{sender}", "data": data, "from": {"id": sender, **NAMES.get(sender, {})}, "message": {"chat": {"id": GROUP}, "message_thread_id": thread}},
    }


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


@pytest.fixture
async def bot(office) -> AsyncIterator[FakeBot]:
    fake = FakeBot()
    office.telegram = TelegramBridge(office, fake)
    ready = asyncio.Event()
    task = asyncio.create_task(office.telegram.run(ready))
    await ready.wait()
    await office.telegram.handle_update(msg("/start", LAN))
    assert office.telegram.chat_id == GROUP
    yield fake
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def answers(bot: FakeBot) -> list[str]:
    return [p.get("text", "") for p in bot.sent("answerCallbackQuery")]


async def test_anyone_in_the_group_answers_under_their_telegram_name(office: Office, bot: FakeBot) -> None:
    tg = office.telegram
    ticket = await office.tickets.create("Hoàn tiền", description="x")
    await office.db.execute("UPDATE tickets SET stage = 'understand', stage_template = 'code' WHERE id = ?", (ticket.id,))
    item = await office.interactions.create(
        InteractionKind.QUESTION, {"question": "VIP?", "options": ["Có", "Không"], "recommended": "Có", "asked_by": "Minions"}, ticket_id=ticket.id
    )
    await tg.handle_update(press(f"i:{item.id}:o0", STRANGER))  # never registered: their @username is their name
    resolved = await office.interactions.get(item.id)
    assert resolved.status.value == "answered" and resolved.response == {"answer": "Có", "answered_by": "@bao_ngo"}
    assert resolved.resolved_by == "@bao_ngo"
    assert not any("đăng ký" in p.get("text", "") for p in bot.sent()), "nobody is asked to register"


async def test_a_gate_approved_on_telegram_keeps_the_display_name(office: Office, bot: FakeBot) -> None:
    tg = office.telegram
    await tg.handle_update(msg("/task research So sánh 3 cổng thanh toán", LAN))
    ticket = (await office.tickets.list(limit=1))[0]
    assert ticket.owner_user_id == "Lan", "who asked is their Telegram name"
    await office.tickets.put_document(ticket.id, "requirements", "AC-1: Given a When b Then c", author="Minions", base_revision=None)
    await office.tickets.put_document(ticket.id, "dossier", "# Dossier", author="Minions", base_revision=None)
    stage = await office.stages.stage_def(await office.tickets.get(ticket.id))
    gate = await office.stages._open_gate(await office.tickets.get(ticket.id), stage, "requirement", "xong", [], run_id=None)

    await tg.handle_update(press(f"i:{gate.id}:y", MINH))
    resolved = await office.interactions.get(gate.id)
    assert resolved.status.value == "answered" and resolved.response["approved"] is True
    assert resolved.resolved_by == "Minh Trần" and resolved.response["by_name"] == "Minh Trần" and resolved.response["at"]


async def test_task_command_opens_a_ticket_topic_and_gate_reply_sends_it_back(office: Office, bot: FakeBot) -> None:
    tg = office.telegram
    await tg.handle_update(msg("/task research So sánh 3 cổng thanh toán", LAN))
    ticket = (await office.tickets.list(limit=1))[0]
    assert ticket.stage == "understand" and ticket.stage_template == "research" and ticket.owner_user_id
    topics = [p["name"] for p in bot.sent("createForumTopic")]
    assert any(ticket.key in n for n in topics)
    thread = await tg.topic_for(ticket.origin_conversation_id)

    # a message in the ticket's topic is a comment on the ticket (the AI hears it), attributed to the person
    await tg.handle_update(msg("Ưu tiên phí thấp", LAN, thread))
    comments = await office.tickets.comments(ticket.id, limit=50)
    assert any(c.body == "Ưu tiên phí thấp" and c.author_id == "Lan" and c.author_kind == "user" for c in comments)

    # /status in the topic
    await tg.handle_update(msg("/status", LAN, thread))
    assert any("Giai đoạn" in p["text"] and ticket.key in p["text"] for p in bot.sent())

    # a gate card; a plain reply is a remark on the ticket, "trả lại: …" sends the stage back with the note
    await office.tickets.put_document(ticket.id, "requirements", "AC-1: Given a When b Then c", author="Minions", base_revision=None)
    await office.tickets.put_document(ticket.id, "dossier", "# Dossier", author="Minions", base_revision=None)
    stage = await office.stages.stage_def(await office.tickets.get(ticket.id))
    gate = await office.stages._open_gate(await office.tickets.get(ticket.id), stage, "requirement", "xong", [], run_id=None)
    card = None
    for _ in range(100):  # the notifier posts the card asynchronously
        card = await office.db.fetchone("SELECT message_id FROM telegram_cards WHERE interaction_id = ?", (gate.id,))
        if card:
            break
        await asyncio.sleep(0.02)
    assert card, "the gate card was posted in the ticket topic"
    card_text = next(p["text"] for p in bot.sent() if "cần duyệt" in p["text"])
    assert "Reply tin này để hỏi hoặc góp ý (không trả lại)" in card_text and "requirements bản 1" in card_text

    await tg.handle_update(msg("AC-1 có tính phí quốc tế không?", LAN, thread, reply_to={"message_id": card["message_id"]}))
    assert (await office.interactions.get(gate.id)).status.value == "pending"  # a question does not send the stage back
    comments = await office.tickets.comments(ticket.id, limit=50)
    assert any(c.body == "AC-1 có tính phí quốc tế không?" and c.author_id == "Lan" for c in comments)
    hint = bot.sent()[-1]
    assert "chưa" in hint["text"] and "trả lại: lý do" in hint["text"] and hint["message_thread_id"] == thread

    await tg.handle_update(msg("Trả lại: Thiếu tiêu chí về phí quốc tế", LAN, thread, reply_to={"message_id": card["message_id"]}))
    resolved = await office.interactions.get(gate.id)
    assert resolved.response["approved"] is False and resolved.response["note"] == "Thiếu tiêu chí về phí quốc tế"
    runs = await office.stages.runs(ticket.id)
    assert runs[-1].attempt == 2 and runs[-1].stage == "understand"


async def test_reject_button_asks_for_the_reason_first(office: Office, bot: FakeBot) -> None:
    tg = office.telegram
    await tg.handle_update(msg("/task research So sánh 3 cổng thanh toán", LAN))
    ticket = (await office.tickets.list(limit=1))[0]
    thread = await tg.topic_for(ticket.origin_conversation_id)
    await office.tickets.put_document(ticket.id, "requirements", "AC-1: Given a When b Then c", author="Minions", base_revision=None)
    await office.tickets.put_document(ticket.id, "dossier", "# Dossier", author="Minions", base_revision=None)
    stage = await office.stages.stage_def(await office.tickets.get(ticket.id))
    gate = await office.stages._open_gate(await office.tickets.get(ticket.id), stage, "requirement", "xong", [], run_id=None)

    await tg.handle_update(press(f"i:{gate.id}:n", LAN, thread))
    assert (await office.interactions.get(gate.id)).status.value == "pending"  # nothing is sent back without a reason
    assert "ghi lý do trả lại" in bot.sent()[-1]["text"] and bot.sent()[-1]["message_thread_id"] == thread
    await tg.handle_update(msg("/cancel", LAN, thread))
    await tg.handle_update(msg("chưa có gì", LAN, thread))
    assert (await office.interactions.get(gate.id)).status.value == "pending"  # cancelled: the next message is a plain comment

    await tg.handle_update(press(f"i:{gate.id}:n", LAN, thread))
    await tg.handle_update(msg("Thiếu AC về phí quốc tế", LAN, thread))
    resolved = await office.interactions.get(gate.id)
    assert resolved.status.value == "answered" and resolved.response["approved"] is False and resolved.response["note"] == "Thiếu AC về phí quốc tế"
    assert "Đã trả lại" in bot.sent()[-1]["text"]
