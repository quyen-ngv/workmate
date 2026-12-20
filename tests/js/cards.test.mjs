// AO-38: which cards a pane shows and in what order, the line of an answered card, the order of the VIỆC list while
// the mouse is on it (src/mimions/web/static/team/cards.js). Run: node --test tests/js
import assert from "node:assert/strict";
import { test } from "node:test";

import { answeredText, cardList, sideOrder } from "../../src/mimions/web/static/team/cards.js";

const question = (id) => ({ id, kind: "question", payload: { question: `Câu hỏi ${id}` } });
const row = (ticket, status = "idle") => ({ ticket, status, title: `Việc ${ticket}` });
const ids = (items) => items.map((x) => x.id);
const keys = (tickets) => tickets.map((t) => t.ticket);

test("AC-1 an answered card reads 'Đã trả lời: <answer> · <who>' (the page adds icon check)", () => {
  assert.equal(answeredText("Giữ AO-15", "Lan"), "Đã trả lời: Giữ AO-15 · Lan");
});

test("AC-4 an answered card no longer pending stays at its place", () => {
  const answered = { q2: { item: question("q2") } };

  const shown = cardList(["q1", "q2", "q3"], [question("q1"), question("q3")], answered);

  assert.deepEqual(ids(shown), ["q1", "q2", "q3"]);
});

test("AC-4 no pending and no answered card: nothing shown", () => {
  assert.deepEqual(cardList(["q1", "q2"], [], {}), []);
});

test("AC-4 a card gone without an answer from this page leaves the list", () => {
  assert.deepEqual(ids(cardList(["q1", "q2"], [question("q2")], {})), ["q2"]);
});

test("AC-8 a new card goes after the cards already shown", () => {
  const shown = cardList(["q1", "q2"], [question("q3"), question("q1"), question("q2")], {});

  assert.deepEqual(ids(shown), ["q1", "q2", "q3"]);
});

test("AC-8 nothing shown yet: the pending order", () => {
  assert.deepEqual(ids(cardList([], [question("q2"), question("q1")], {})), ["q2", "q1"]);
});

test("AC-9 frozen: the rows keep the order shown, with the board's latest data", () => {
  const board = [row("AO-3", "needs_you"), row("AO-1"), row("AO-2")];

  const rows = sideOrder(["AO-1", "AO-2", "AO-3"], board);

  assert.deepEqual(rows, [row("AO-1"), row("AO-2"), row("AO-3", "needs_you")]);
});

test("AC-9 frozen: a new ticket goes last, a ticket gone from the board leaves", () => {
  const board = [row("AO-4"), row("AO-3"), row("AO-1")];

  assert.deepEqual(keys(sideOrder(["AO-1", "AO-2", "AO-3"], board)), ["AO-1", "AO-3", "AO-4"]);
});

test("AC-10 not frozen: the board's order", () => {
  const board = [row("AO-3"), row("AO-1"), row("AO-2")];

  assert.deepEqual(keys(sideOrder(null, board)), ["AO-3", "AO-1", "AO-2"]);
});
