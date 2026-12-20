// AO-47: the "Thời gian chờ" tables of Số đo and the priority labels. Run: node --test tests/js/waits.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { priorityLabel, priorityOptions } from "../../src/minions/web/static/team/priority.js";
import { reasonRows, ticketRows } from "../../src/minions/web/static/team/waits.js";

test("AC-4 the reason table lists the 9 reasons in order, in hours to one decimal", () => {
  const rows = reasonRows({ reasons: [{ reason: "capacity", seconds: 7200, count: 3 }, { reason: "overlap", seconds: 5000, count: 1 }] });
  assert.deepEqual(rows.map((r) => r.reason), ["queue", "overlap", "blocker", "capacity", "quota", "budget", "paused", "restart", "human"]);
  assert.deepEqual(rows[1], { reason: "overlap", label: "Cùng sửa một đoạn code", hours: 1.4, count: 1 });
  assert.deepEqual(rows[3], { reason: "capacity", label: "Hết chỗ chạy", hours: 2, count: 3 });
});

test("AC-4 a reason without data shows 0 hours", () => {
  const rows = reasonRows({ reasons: [] });
  assert.deepEqual(rows[8], { reason: "human", label: "Chờ người", hours: 0, count: 0 });
});

test("AC-4 the ticket table names the reason the ticket waited longest for", () => {
  const rows = ticketRows({ tickets: [{ key: "AO-45", seconds: 10800, reasons: { capacity: 600, overlap: 10200 } }] });
  assert.deepEqual(rows, [{ key: "AO-45", hours: 3, top: "Cùng sửa một đoạn code" }]);
});

test("AC-9 every priority has a Vietnamese label", () => {
  assert.deepEqual(["critical", "high", "medium", "low"].map(priorityLabel), ["Khẩn cấp", "Cao", "Thường", "Thấp"]);
});

test("AC-9 the priority picker selects the ticket's priority", () => {
  assert.match(priorityOptions("critical"), /<option value="critical" selected>Khẩn cấp<\/option>/);
  assert.doesNotMatch(priorityOptions("critical"), /value="medium" selected/);
});
