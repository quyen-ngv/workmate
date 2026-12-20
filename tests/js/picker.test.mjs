// AO-72: the model picker (src/mimions/web/static/team/picker.js). Run: node --test tests/js/*.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { catalogList, catalogOptions, filterCatalog, groupTitle, modelCatalog, providerState } from "../../src/mimions/web/static/team/picker.js";

const DEEPSEEK = { input_price: 0.27, output_price: 1.1, context_window: 64000, tools: true, vision: false, reasoning: true };

function provider(id, overrides = {}) {
  return {
    id, enabled: true, secret_ref: `conn_${id}`, health: { state: "ok" },
    config: { base_url: "https://openrouter.ai/api/v1", models: { "deepseek/deepseek-chat": DEEPSEEK } }, ...overrides,
  };
}

function adapters(...connections) {
  return [{ name: "jira_cloud", connections: [] }, { name: "openai_compatible", connections }];
}

const OLLAMA = provider("ollama", { secret_ref: null, config: { base_url: "http://localhost:11434/v1", models: { "qwen2.5-coder:32b": { input_price: 0, output_price: 0 } } } });

test("AC-2 models sit under their provider with its kind", () => {
  const groups = modelCatalog({}, adapters(provider("openrouter"), OLLAMA));

  assert.deepEqual(groups.map(groupTitle), ["Anthropic · CLI", "Kiro · CLI", "openrouter · API", "ollama · local"]);
});

test("AC-2 a provider's model row shows context window, price per 1M and its tags", () => {
  const html = catalogList(modelCatalog({}, adapters(provider("openrouter"))).slice(2), "");

  assert.match(html, /64k context · \$0\.27 \/ \$1\.1 mỗi 1M<\/span> <span class="tag">tool<\/span><span class="tag">reasoning<\/span>/);
});

test("AC-2 with only Claude and Kiro there are two groups and a model without a price reads 'giá —'", () => {
  const groups = modelCatalog({}, []);

  assert.deepEqual([groups.map((g) => g.id), catalogList(groups, "").includes("context — · giá —")], [["anthropic", "kiro"], true]);
});

test("AC-1 a provider's model is offered as '<connection id>:<model>'", () => {
  const html = catalogOptions(modelCatalog({}, adapters(provider("openrouter"))), "openrouter:deepseek/deepseek-chat", "Theo Cài đặt › AI");

  assert.match(html, /<option value="openrouter:deepseek\/deepseek-chat" selected >openrouter · deepseek\/deepseek-chat<\/option>/);
});

test("AC-3 'deep' leaves only the model whose id holds it", () => {
  const groups = filterCatalog(modelCatalog({}, adapters(provider("openrouter"), OLLAMA)), "deep");

  assert.deepEqual(groups.flatMap((g) => g.models.map((m) => m.value)), ["openrouter:deepseek/deepseek-chat"]);
});

test("AC-3 the search ignores case", () => {
  const groups = filterCatalog(modelCatalog({}, adapters(provider("openrouter"))), "DEEP");

  assert.deepEqual(groups.flatMap((g) => g.models.map((m) => m.value)), ["openrouter:deepseek/deepseek-chat"]);
});

test("AC-3 an empty search keeps every model", () => {
  const groups = modelCatalog({}, adapters(provider("openrouter")));

  assert.equal(filterCatalog(groups, "").flatMap((g) => g.models).length, 5);
});

test("AC-3 a search nothing matches says so", () => {
  const groups = filterCatalog(modelCatalog({}, adapters(provider("openrouter"))), "zzz");

  assert.equal(catalogList(groups, ""), '<div class="empty">Không có model khớp</div>');
});

test("AC-4 a provider without a key is dimmed, says 'thiếu key', cannot be picked and offers 'Kết nối'", () => {
  const html = catalogList(modelCatalog({}, adapters(provider("openrouter", { secret_ref: null }))).slice(2), "");

  assert.match(html, /class="model-row off ".*aria-disabled="true".*data-model-pick="openrouter:deepseek\/deepseek-chat" disabled>.*thiếu key<\/span><button class="btn small" data-model-connect="openrouter">/s);
});

test("AC-4 the <select> keeps a model of a provider without a key out of reach", () => {
  const html = catalogOptions(modelCatalog({}, adapters(provider("openrouter", { secret_ref: null }))), "", "");

  assert.match(html, /<option value="openrouter:deepseek\/deepseek-chat"  disabled>openrouter · deepseek\/deepseek-chat \(thiếu key\)<\/option>/);
});

for (const [name, connection, state] of [
  ["a configured provider", provider("openrouter"), "đã cấu hình"],
  ["a provider without a key", provider("openrouter", { secret_ref: null }), "thiếu key"],
  ["a provider whose key the office cannot read", provider("openrouter", { health: { state: "unconfigured" } }), "thiếu key"],
  ["a local server that does not answer", { ...OLLAMA, health: { state: "error" } }, "local không chạy"],
  ["a local server without a key", OLLAMA, "đã cấu hình"],
  ["a provider turned off", provider("openrouter", { enabled: false }), "đang tắt"],
]) {
  test(`AC-4 ${name} reads '${state}'`, () => {
    assert.equal(providerState(connection), state);
  });
}
