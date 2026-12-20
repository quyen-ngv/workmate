// AO-72: tokens and cost on the page (src/minions/web/static/team/usage.js), the same cases as tests/test_usage_format.py.
// Run: node --test tests/js
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { cacheHitText, costText, formatCost, formatTokens, usageText } from "../../src/minions/web/static/team/usage.js";

const CASES = JSON.parse(readFileSync(new URL("../fixtures/usage_format.json", import.meta.url), "utf-8"));

for (const { count, text } of CASES.tokens) {
  test(`AC-9 ${count} tokens read '${text}'`, () => {
    assert.equal(formatTokens(count), text);
  });
}

for (const { usd, text } of CASES.cost) {
  test(`AC-9 $${usd} reads '${text}'`, () => {
    assert.equal(formatCost(usd), text);
  });
}

for (const { name, usage, text } of CASES.usage) {
  test(`AC-8 ${name} reads '${text}'`, () => {
    assert.equal(usageText(usage), text);
  });
}

test("AC-8 the ticket header of a stage the runtime did not measure has no '0.0k tok'", () => {
  assert.equal(usageText({ unmeasured: 1, model: "openrouter:deepseek/deepseek-chat" }), "không đo được");
});

test("AC-10 a local model's turn costs '$0'", () => {
  assert.equal(costText({ input_tokens: 5000, model: "ollama:qwen2.5-coder:32b" }, 0), "$0");
});

test("AC-8 a provider without a price reads its cost 'không đo được'", () => {
  assert.equal(costText({ input_tokens: 1200, cost_unmeasured: true }, null), "không đo được");
});

test("AO-70 AC-12 a CLI's cost priced by the office reads '(ước tính)'", () => {
  assert.equal(costText({ input_tokens: 1000, output_tokens: 200, cost_estimated: true }, 0.004), "<$0.01 (ước tính)");
});

test("AO-77 AC-12 read 967, write 23, input 10 reads 'cache 96,7%'", () => {
  assert.equal(cacheHitText({ cache_read_tokens: 967, cache_write_tokens: 23, input_tokens: 10, output_tokens: 400 }), "cache 96,7%");
});

test("AO-77 AC-12 a ticket without tokens shows no cache hit", () => {
  assert.equal(cacheHitText({}), "");
});

test("AO-77 AC-12 only output tokens shows no cache hit", () => {
  assert.equal(cacheHitText({ output_tokens: 500 }), "");
});
