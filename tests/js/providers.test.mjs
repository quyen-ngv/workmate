// AO-101: the cards of Kết nối › Model AI (src/minions/web/static/team/providers.js). Run: node --test tests/js/*.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { catalogBar, claudeCard, cliCard, localBody, localCard, templateBody, templateCard } from "../../src/minions/web/static/team/providers.js";

const FAKE_KEY = `khoa-gia-${Date.now().toString(36)}`;  // made at run time: no key-like text in the repo
const DEEPSEEK = {
  id: "deepseek", name: "DeepSeek", base_url: "https://api.deepseek.com", catalog: "deepseek", key_url: "https://platform.deepseek.com/api_keys",
  auth_header: "bearer", note: "", models: { "deepseek-v4-pro": { input_price: 0.55, output_price: 2.19, context_window: 128000, tools: true }, "deepseek-flash": {} },
};
const AZURE = { ...DEEPSEEK, id: "azure", name: "Azure OpenAI", base_url: "https://{resource}.openai.azure.com/openai/v1", catalog: "azure", auth_header: "api-key" };
const OLLAMA = { id: "ollama", name: "Ollama", base_url: "http://127.0.0.1:11434/v1", models: { "qwen2.5-coder:32b": { tools: true }, "llama3.1:8b": { tools: true } } };

// ---- AC-1: a template and a key make the connection, no JSON ---------------------------------------------------------

test("AO-101 AC-1 template and key give a connection with the template's address, catalog and models", () => {
  const body = templateBody(DEEPSEEK, ` ${FAKE_KEY} `, DEEPSEEK.base_url);

  assert.deepEqual(body, {
    id: "deepseek", use: "openai_compatible", secret: { api_key: FAKE_KEY },
    config: { base_url: "https://api.deepseek.com", catalog: "deepseek", auth_header: "bearer", models: { "deepseek-v4-pro": {}, "deepseek-flash": {} } },
  });  // TC-1
});

test("AO-101 AC-1 template without a key is refused with 'Dán API key'", () => {
  assert.throws(() => templateBody(DEEPSEEK, "  ", DEEPSEEK.base_url), { message: "Dán API key" });  // TC-2
});

test("AO-101 AC-1 Azure address with {resource} left in is refused until the person fills it", () => {
  assert.throws(() => templateBody(AZURE, "az-key-1", AZURE.base_url), { message: "Điền resource vào địa chỉ API" });  // TC-1
});

test("AO-101 AC-1 the address the person confirmed is the one saved", () => {
  const body = templateBody(AZURE, "az-key-1", "https://cty-lan.openai.azure.com/openai/v1");

  assert.deepEqual([body.config.base_url, body.config.auth_header], ["https://cty-lan.openai.azure.com/openai/v1", "api-key"]);  // TC-1
});

test("AO-101 AC-1 template card shows price and context of a model the catalog knows, '—' for one it does not", () => {
  const html = templateCard(DEEPSEEK, false);

  assert.deepEqual([html.includes("128k context · $0.55 / $2.19 mỗi 1M"), html.includes("context — · giá —"), html.includes("data-template-key")], [true, true, true]);  // TC-1, TC-3
});

test("AO-101 AC-1 a provider already connected has no key form, only a link to its connection", () => {
  const html = templateCard(DEEPSEEK, true);

  assert.deepEqual([html.includes("data-template-key"), html.includes('data-model-connect="deepseek"')], [false, true]);  // TC-1
});

// ---- AC-7: a local server one click away ---------------------------------------------------------------------------

test("AO-101 AC-7 local suggestion gives a connection without key, with the models found", () => {
  assert.deepEqual(localBody(OLLAMA), { id: "ollama", use: "openai_compatible", config: { base_url: "http://127.0.0.1:11434/v1", models: OLLAMA.models } });  // TC-21
});

test("AO-101 AC-7 local card names the server, lists its models and offers 'Thêm Ollama'", () => {
  const html = localCard(OLLAMA);

  assert.match(html, /2 model: <code>qwen2\.5-coder:32b<\/code>, <code>llama3\.1:8b<\/code>.*data-local-add="ollama">Thêm Ollama</s);  // TC-21
});

// ---- AC-9: one card per CLI with its state -------------------------------------------------------------------------

for (const [state, label] of [["not_installed", "chưa cài"], ["signed_out", "chưa đăng nhập"], ["ready", "sẵn sàng"], ["unchecked", "không kiểm được đăng nhập"]]) {
  test(`AO-101 AC-9 a CLI ${state} reads '${label}'`, () => {
    const html = cliCard({ prefix: "goose", name: "Goose", install: "pipx install goose", sign_in: "goose configure", state });

    assert.match(html, new RegExp(`data-cli-state>${label}</span>`));  // TC-26
  });
}

test("AO-101 AC-9 CLI card has its install and sign-in commands and 'Kiểm tra'", () => {
  const html = cliCard({ prefix: "kimi-cli", name: "Kimi CLI", install: "uv tool install kimi-cli", sign_in: "kimi rồi gõ /login", state: "not_installed" });

  assert.deepEqual([html.includes("<code>uv tool install kimi-cli</code>"), html.includes("<code>kimi rồi gõ /login</code>"), html.includes('data-cli-check="kimi-cli">Kiểm tra')], [true, true, true]);  // TC-27
});

// ---- AC-11: token and API key of Claude on one card -----------------------------------------------------------------

test("AO-101 AC-11 Claude card has a token box and an API key box", () => {
  const html = claudeCard({ configured: false }, { configured: false });

  assert.deepEqual([html.includes('data-c="claude_token"'), html.includes('data-c="claude_api_key"')], [true, true]);  // TC-32
});

test("AO-101 AC-11 a saved API key reads 'Đã nhập' and can be removed, never shown", () => {
  const html = claudeCard({ configured: false }, { configured: true });

  assert.deepEqual([html.includes("data-claude-api-key-off"), html.includes("data-claude-token-off")], [true, false]);  // TC-32
});

// ---- AC-3: where the catalog comes from ----------------------------------------------------------------------------

test("AO-101 AC-3 catalog bar names the snapshot until an update, then its date", () => {
  const before = catalogBar({ updated: null, providers: 16, models: 1036 });
  const after = catalogBar({ updated: "2026-12-20T15:02:11+00:00", providers: 16, models: 1040 });

  assert.deepEqual([before.includes("bản chụp trong repo, 16 nhà cung cấp, 1036 model"), after.includes("cập nhật 2026-12-20")], [true, true]);  // TC-6
});
