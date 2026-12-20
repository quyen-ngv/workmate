// AO-41: the restart the office waits for, as the page shows it (src/mimions/web/static/team/live.js restartView).
// Run: node --test tests/js
import assert from "node:assert/strict";
import { test } from "node:test";

import { restartView } from "../../src/mimions/web/static/team/live.js";

const labels = (view) => view.line.buttons.map((b) => b.label);

test("AC-1 two runs in progress read 'Chờ 2 lượt xong để khởi động lại'", () => {
  const view = restartView({ supervised: true, pending: true, waiting: 2, overdue: false, wait_min: 10 });
  assert.equal(view.line.text, "Chờ 2 lượt xong để khởi động lại");
});

test("AC-1 while waiting the only button is Huỷ", () => {
  const view = restartView({ supervised: true, pending: true, waiting: 2, overdue: false, wait_min: 10 });
  assert.deepEqual(labels(view), ["Huỷ"]);
});

test("AC-5 no wait means no status line", () => {
  assert.equal(restartView({ supervised: true, pending: false, wait_min: 10 }).line, null);
});

test("AC-5 before the status loads there is no status line", () => {
  assert.equal(restartView(null).line, null);
});

test("AC-6 overdue shows Chờ thêm 10 phút, Cắt luôn and Huỷ", () => {
  const view = restartView({ supervised: true, pending: true, waiting: 1, overdue: true, wait_min: 10 });
  assert.deepEqual(labels(view), ["Chờ thêm 10 phút", "Cắt luôn", "Huỷ"]);
});

test("AC-6 the extend button follows the limit set", () => {
  const view = restartView({ supervised: true, pending: true, waiting: 1, overdue: true, wait_min: 5 });
  assert.equal(labels(view)[0], "Chờ thêm 5 phút");
});

test("AC-6 each button names the action it sends", () => {
  const view = restartView({ supervised: true, pending: true, waiting: 1, overdue: true, wait_min: 10 });
  assert.deepEqual(view.line.buttons.map((b) => b.cmd), ["extend", "now", "cancel"]);
});

test("AC-10 not supervised: the Settings button is off with the hint", () => {
  assert.deepEqual(restartView({ supervised: false, pending: false, wait_min: 10 }).button, { disabled: true, hint: "chạy office bằng mimions supervise để dùng" });
});

test("AC-10 supervised and not waiting: the Settings button works, no hint", () => {
  assert.deepEqual(restartView({ supervised: true, pending: false, wait_min: 10 }).button, { disabled: false, hint: "" });
});

test("AC-1 while waiting the Settings button is off", () => {
  assert.equal(restartView({ supervised: true, pending: true, waiting: 1, overdue: false, wait_min: 10 }).button.disabled, true);
});
