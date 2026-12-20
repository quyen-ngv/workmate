// AO-52: what "Cần tôi" lists and counts, the link on a chat line about a ticket
// (src/mimions/web/static/team/cards.js). Run: node --test tests/js
import assert from "node:assert/strict";
import { test } from "node:test";

import { inboxTickets, systemLine } from "../../src/mimions/web/static/team/cards.js";

const esc = (v) => String(v ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const row = (ticket, extra = {}) => ({ ticket, title: `Việc ${ticket}`, status: "idle", needs_viewer: false, ...extra });

test("AC-2 Cần tôi lists the tickets waiting for the viewer, a ticket without stages too", () => {
  const board = [row("AO-44", { stage: null, status: "needs_you", needs_viewer: true }), row("AO-50"), row("AO-51", { status: "needs_you", needs_viewer: true })];

  const mine = inboxTickets(board);

  assert.deepEqual(mine.map((t) => t.ticket), ["AO-44", "AO-51"]);
});

test("AC-2 nothing waits for the viewer: an empty list", () => {
  assert.deepEqual(inboxTickets([row("AO-50"), row("AO-51", { status: "working" })]), []);
});

test("AC-3 a chat line about a ticket ends with a link that opens it", () => {
  const message = { author_kind: "system", body: "Mimions hỏi: Q1 chọn A hay B?", meta: { interaction_id: "ix_1", ticket_key: "AO-44" } };

  assert.equal(systemLine(message, esc), '<div class="chat-sys">Mimions hỏi: Q1 chọn A hay B? <a href="#AO-44" data-open="AO-44">#AO-44</a></div>');
});

test("AC-3 a chat line without a ticket key has no link", () => {
  const message = { author_kind: "system", body: "Mimions hỏi: <b>gấp</b>", meta: { interaction_id: "ix_2" } };

  assert.equal(systemLine(message, esc), '<div class="chat-sys">Mimions hỏi: &lt;b&gt;gấp&lt;/b&gt;</div>');
});
