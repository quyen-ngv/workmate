// AO-26: the CI chip of a ticket at stage pr (src/minions/web/static/team/ci.js). Run: node --test tests/js
import assert from "node:assert/strict";
import { test } from "node:test";

import { ciLink, ciView } from "../../src/minions/web/static/team/ci.js";

test("AC-11 red CI shows 'CI đỏ', the red checks and the rounds used", () => {
  const view = ciView({ status: "red", failed: ["pytest", "mypy"], rounds: 1, limit: 2, waiting: false, people: false });
  assert.deepEqual(view, { label: "CI đỏ", cls: "failed", failed: ["pytest", "mypy"], rounds: "1/2", note: "" });
});

test("AC-11 a stage pr not looked at yet shows 'không có CI' and 0/2", () => {
  assert.deepEqual(ciView({}), { label: "không có CI", cls: "", failed: [], rounds: "0/2", note: "" });
});

test("AC-11 green CI shows 'CI xanh' without check names", () => {
  assert.equal(ciView({ status: "green", failed: [], rounds: 2, limit: 2 }).label, "CI xanh");
});

test("AC-11 running CI shows 'CI đang chạy'", () => {
  assert.equal(ciView({ status: "running", rounds: 0, limit: 2 }).label, "CI đang chạy");
});

test("AC-11 an unknown status reads as 'không có CI'", () => {
  assert.equal(ciView({ status: "weird" }).label, "không có CI");
});

test("AC-7 after a person took over the chip says so", () => {
  assert.equal(ciView({ status: "red", failed: ["pytest"], rounds: 2, limit: 2, people: true }).note, "người tự xử lý");
});

test("AC-5 while the card waits the chip says 'chờ người quyết'", () => {
  assert.equal(ciView({ status: "red", failed: ["pytest"], rounds: 2, limit: 2, waiting: true }).note, "chờ người quyết");
});

test("AC-5 the card keeps an https link of a red check", () => {
  assert.equal(ciLink("https://github.com/acme/shop/actions/runs/42"), "https://github.com/acme/shop/actions/runs/42");
});

test("AC-5 the card drops a link that is not http(s)", () => {
  assert.equal(ciLink("javascript:alert(1)"), "");
});
