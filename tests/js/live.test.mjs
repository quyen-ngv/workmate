// AO-16: the page's live view of a running turn (src/mimions/web/static/team/live.js). Run: node --test tests/js
import assert from "node:assert/strict";
import { test } from "node:test";

import { addUsage, dueText, lineText, nextWaiting, nowText, quotaText, restartHoldText, slotsText, waitView, waitingOf } from "../../src/mimions/web/static/team/live.js";

const START = "2026-12-19T09:00:00Z";
const at = (seconds) => Date.parse(START) + seconds * 1000;

function running(tool, callId, startedAt = START, kind = "search") {
  return { kind, status: "running", call_id: callId, at: startedAt, title: `${tool} …`, fields: { tool } };
}

test("AC-1 a Grep without a result for 61 s reads 'đang chờ Grep · 61s'", () => {
  const line = { what: "Tìm `def (can_ir`", since: START, busy: true, waitTool: "Grep", waitSince: START };
  assert.deepEqual(nowText(line, at(61)), { text: "đang chờ Grep · 61s", warn: false });
});

test("AC-1 the seconds count up", () => {
  assert.equal(waitView("Grep", START, at(62)).text, "đang chờ Grep · 62s");
});

test("AC-1 at 60 s the tool line still shows what it does", () => {
  const line = { what: "Tìm `x`", since: START, busy: true, waitTool: "Grep", waitSince: START };
  assert.deepEqual(nowText(line, at(60)), { text: "Tìm `x` · 1m00s", warn: false });
});

test("AC-2 over 180 s the wait is a warning", () => {
  assert.deepEqual(waitView("code_outline", START, at(181)), { level: "warn", text: "đang chờ code_outline · 181s" });
});

test("AC-2 at 180 s the wait is not yet a warning", () => {
  assert.equal(waitView("Grep", START, at(180)).level, "wait");
});

test("AC-3 a check running 300 s keeps its seconds and no warning", () => {
  const check = { kind: "check", status: "running", call_id: "check:repo:test:1", at: START, title: "Office đang chạy check repo:test (8/14)", fields: { id: "repo:test" } };
  const wait = waitingOf([check]);
  const line = { what: check.title, since: START, busy: true, waitTool: wait?.tool || "", waitSince: wait?.since || "" };
  assert.deepEqual(nowText(line, at(300)), { text: "Office đang chạy check repo:test (8/14) · 5m00s", warn: false });
});

test("AC-3 stage_complete waiting for its checks is no tool wait", () => {
  assert.equal(waitingOf([running("stage_complete", "c1", START, "office")]), null);
});

test("AC-4 the oldest of two running tools is the one waited for", () => {
  const acts = [running("Grep", "c2", "2026-12-19T09:02:10Z"), running("code_outline", "c1", START, "office")];
  assert.deepEqual(waitingOf(acts), { tool: "code_outline", since: START, call_id: "c1" });
});

test("AC-5 the result of the waited tool clears the board's wait", () => {
  const waiting = { tool: "code_outline", since: START, call_id: "c1" };
  assert.equal(nextWaiting(waiting, { kind: "office", status: "ok", call_id: "c1" }, "2026-12-19T09:03:20Z"), null);
});

test("AC-5 a new tool starts the board's wait", () => {
  const started = running("Grep", "c2");
  assert.deepEqual(nextWaiting(null, started, START), { tool: "Grep", since: START, call_id: "c2" });
});

test("AC-5 another tool's result keeps the board's wait", () => {
  const waiting = { tool: "code_outline", since: START, call_id: "c1" };
  assert.equal(nextWaiting(waiting, { kind: "search", status: "ok", call_id: "c2" }, START), waiting);
});

test("AC-5 after the result the timeline has no wait", () => {
  const done = { ...running("Grep", "c1"), status: "ok" };
  assert.equal(waitingOf([done]), null);
});

test("AC-5 quiet for over 180 s without a tool still warns as before", () => {
  const line = { what: "AI đang nghĩ / chuẩn bị bước tiếp theo", since: START, busy: false, waitTool: "", waitSince: "" };
  assert.deepEqual(nowText(line, at(200)), { text: "AI đang nghĩ / chuẩn bị bước tiếp theo · 3m20s · lâu không có hoạt động mới, có thể đang kẹt", warn: true });
});

test("AC-6 a message's tokens add to the stage's", () => {
  const stage = { input_tokens: 100, output_tokens: 20, cache_read_tokens: 0, cache_write_tokens: 0, credits: 0 };
  const delta = { input_tokens: 5, output_tokens: 7, cache_read_tokens: 1000, cache_write_tokens: 50 };
  assert.deepEqual(addUsage(stage, delta), { input_tokens: 105, output_tokens: 27, cache_read_tokens: 1000, cache_write_tokens: 50, credits: 0 });
});

test("AC-6 a stage without tokens yet starts from the message", () => {
  assert.deepEqual(addUsage(undefined, { input_tokens: 3 }), { input_tokens: 3 });
});

test("AC-13 a thinking line folds to 'Suy nghĩ'", () => {
  assert.equal(lineText({ kind: "thinking", title: "The user wants the board to show the waiting tool…" }), "Suy nghĩ");
});

test("AC-13 other lines keep their title", () => {
  assert.equal(lineText({ kind: "search", title: "Tìm `x`" }), "Tìm `x`");
});

test("AO-79 AC-3 the quota band says the share used and the local time it runs again", () => {
  const until = new Date(2026, 11, 20, 8, 10).getTime() / 1000;  // 08:10 in the browser's time
  assert.equal(quotaText({ until, utilization: 0.94 }), "Office đang giữ ticket mới vì hạn mức AI (đã dùng 94%) · chạy lại ~08:10");
});

test("AO-79 AC-3 a hold without a known reset leaves out the time", () => {
  assert.equal(quotaText({ until: null, utilization: 0.94 }), "Office đang giữ ticket mới vì hạn mức AI (đã dùng 94%)");
});

test("AO-82 AC-3 the quota band names the five-hour limit", () => {
  assert.equal(quotaText({ until: null, utilization: 0.93, kind: "five_hour" }), "Office đang giữ ticket mới vì hạn mức AI 5 giờ (đã dùng 93%)");
});

test("AO-82 AC-3 the quota band names the seven-day limit", () => {
  assert.equal(quotaText({ until: null, utilization: 0.88, kind: "seven_day" }), "Office đang giữ ticket mới vì hạn mức AI 7 ngày (đã dùng 88%)");
});

test("AO-79 AC-3 nothing held shows no band", () => {
  assert.equal(quotaText(null), null);
});

test("AO-83 AC-3 the restart band names the merged ticket and the runs still to stop", () => {
  assert.equal(restartHoldText({ ticket: "AO-75", since: 1_800_000_000, runs: 2 }), "Office khởi động lại sau merge AO-75: chờ 2 lượt dừng ở bước kế");
});

test("AO-83 AC-3 with no run left the restart band says it is restarting", () => {
  assert.equal(restartHoldText({ ticket: "AO-75", since: 1_800_000_000, runs: 0 }), "Office khởi động lại sau merge AO-75: đang khởi động lại");
});

test("AO-83 AC-3 no restart held shows no restart band", () => {
  assert.equal(restartHoldText(null), null);
});

test("AO-92 AC-5 a due date reads hẹn day/month", () => {
  assert.equal(dueText("2027-01-03"), "hẹn 03/01");
});

test("AO-92 AC-5 a due time reads the day/month of its date", () => {
  assert.equal(dueText("2027-12-31T09:00:00Z"), "hẹn 31/12");
});

test("AO-92 AC-6 three ticket runs of four slots read Đang chạy 3/4", () => {
  assert.equal(slotsText({ running: 3, capacity: 4, runs: [] }), "Đang chạy 3/4");
});

test("AO-92 AC-6 no run reads Đang chạy 0/4", () => {
  assert.equal(slotsText({ running: 0, capacity: 4, runs: [] }), "Đang chạy 0/4");
});

test("AO-92 AC-6 no slots from an older office reads Đang chạy 0/0", () => {
  assert.equal(slotsText(undefined), "Đang chạy 0/0");
});
