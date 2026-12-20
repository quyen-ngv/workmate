// Kết nối › Model AI as a grid of cards (AO-101), without the DOM (tests/js/providers.test.mjs): the Claude card, one card
// per ready-made provider (GET /api/model-catalog templates), one per LLM server found on this machine
// (GET /api/connections/local) and one per coding-agent CLI (GET /api/setup/clis).

import { PROVIDER_USE } from "./picker.js";

export const CLI_STATE = {
  not_installed: ["", "chưa cài"],
  signed_out: ["bad", "chưa đăng nhập"],
  ready: ["working", "sẵn sàng"],
  unchecked: ["", "không kiểm được đăng nhập"],
};
const PLACEHOLDER = /\{(resource|region)\}/;

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

// The body of POST /api/connections for a ready-made provider. `baseUrl` is the address the person saw and confirmed in
// the form (CD-1); the models are the template's suggestions, their facts come from the catalog when read.
export function templateBody(template, key, baseUrl) {
  if (!String(key || "").trim()) throw new Error("Dán API key");
  const address = String(baseUrl || "").trim();
  const missing = address.match(PLACEHOLDER);
  if (missing) throw new Error(`Điền ${missing[1]} vào địa chỉ API`);
  const config = { base_url: address, catalog: template.catalog, auth_header: template.auth_header, models: Object.fromEntries(Object.keys(template.models).map((m) => [m, {}])) };
  return { id: template.id, use: PROVIDER_USE, config, secret: { api_key: key.trim() } };
}

// The body of POST /api/connections for an LLM server found on this machine: no key, its models as found.
export function localBody(suggestion) {
  return { id: suggestion.id, use: PROVIDER_USE, config: { base_url: suggestion.base_url, models: suggestion.models } };
}

function priceText(facts) {
  if (facts.input_price == null || facts.output_price == null) return "giá —";
  return `$${facts.input_price} / $${facts.output_price} mỗi 1M`;
}

function contextText(facts) {
  return facts.context_window ? `${Math.round(facts.context_window / 1000)}k context` : "context —";
}

// A template from GET /api/model-catalog: `models` maps each suggested model to what the catalog knows of it.
export function templateCard(template, connected) {
  const rows = Object.entries(template.models).map(([id, facts]) => `<li><code>${esc(id)}</code> <span class="rev">${contextText(facts)} · ${priceText(facts)}</span>${facts.tools === false ? ` <span class="chip warn">không có tool calling</span>` : ""}</li>`).join("");
  const form = connected
    ? `<div class="rev">Đã kết nối: <button type="button" class="link" data-model-connect="${esc(template.id)}">mở kết nối ${esc(template.id)}</button></div>`
    : `<div class="form" data-template-form="${esc(template.id)}">
        <label>API key<input type="password" autocomplete="off" data-template-key placeholder="dán key"></label>
        <label>Địa chỉ API<input data-template-url value="${esc(template.base_url)}"></label>
        <button class="btn primary" data-template-add="${esc(template.id)}">Thêm</button></div>
      <div class="card-error" role="alert" data-template-error hidden></div>`;
  return `<div class="rule model-card" data-template="${esc(template.id)}"><div class="h"><b>${esc(template.name)}</b><span class="chip ${connected ? "working" : ""}">${connected ? "đã kết nối" : "API"}</span></div>
    <div class="b">Lấy key: <a href="${esc(template.key_url)}" target="_blank" rel="noopener noreferrer">${esc(template.key_url)}</a>${template.note ? `\n${esc(template.note)}` : ""}</div>
    <ul class="model-suggest">${rows}</ul>${form}</div>`;
}

// An LLM server running on this machine, offered one click away (AC-7).
export function localCard(suggestion) {
  const models = Object.keys(suggestion.models);
  return `<div class="rule model-card" data-local="${esc(suggestion.id)}"><div class="h"><b>${esc(suggestion.name)} đang chạy trên máy</b><span class="chip working">local</span></div>
    <div class="b"><code>${esc(suggestion.base_url)}</code> · ${models.length} model: ${models.map((m) => `<code>${esc(m)}</code>`).join(", ")}</div>
    <div class="form"><button class="btn primary" data-local-add="${esc(suggestion.id)}">Thêm ${esc(suggestion.name)}</button></div></div>`;
}

// A coding-agent CLI (AC-9): its state, how to install it and sign in, and "Kiểm tra" to look again.
export function cliCard(cli) {
  const [cls, label] = CLI_STATE[cli.state] || CLI_STATE.unchecked;
  return `<div class="rule model-card" data-cli="${esc(cli.prefix)}"><div class="h"><b>${esc(cli.name)}</b><span class="chip ${cls}" data-cli-state>${label}</span></div>
    <div class="b">Cài: <code>${esc(cli.install)}</code>
Đăng nhập: <code>${esc(cli.sign_in)}</code>
Model: <code>${esc(cli.prefix)}:&lt;model&gt;</code></div>
    <div class="form"><button class="btn small" data-cli-check="${esc(cli.prefix)}">Kiểm tra</button></div></div>`;
}

const savedChip = (saved) => `<span class="chip ${saved ? "working" : ""}">${saved ? "Đã nhập" : "Chưa nhập"}</span>`;

// One way to sign the Claude CLI in: its state, how to get the secret, a password box; the value never comes back.
function claudeSecretBox({ name, saved, title, guide, input, placeholder }) {
  return `<div class="claude-secret" data-claude-${name}><div class="h"><b>${title}</b>${savedChip(saved)}</div>
      <div class="b">${guide}</div>
      <div class="form"><label>${saved ? "Nhập mới" : "Dán vào đây"}<input data-c="${input}" type="password" autocomplete="off" placeholder="${placeholder}"></label>
        <button class="btn primary" data-save-claude-${name}>Lưu</button>${saved ? `<button class="btn bad" data-claude-${name}-off>Xoá</button>` : ""}</div>
      <div class="card-error" role="alert" data-claude-${name}-error hidden></div></div>`;
}

// The Claude card (AC-11): the office's own token (AO-98) and an Anthropic API key, which wins when both are saved.
export function claudeCard(token, apiKey) {
  const tokenBox = claudeSecretBox({
    name: "token", saved: Boolean(token?.configured), title: "Token gói Claude", input: "claude_token", placeholder: "sk-ant-oat01-…",
    guide: `Dùng hạn mức gói Claude của bạn với thư mục cấu hình riêng của office, nên email tài khoản không còn vào prompt (bỏ email khỏi prompt).
Lấy token: chạy <code>claude setup-token</code> trên máy chạy office rồi dán token nó in ra. Token hết hạn thì ticket chờ tới khi bạn nhập token mới.`,
  });
  const keyBox = claudeSecretBox({
    name: "api-key", saved: Boolean(apiKey?.configured), title: "API key Anthropic", input: "claude_api_key", placeholder: "sk-ant-api03-…",
    guide: `Trả theo token qua Anthropic API, không cần gói Claude. Lấy key ở <code>console.anthropic.com</code> › API keys.`,
  });
  return `<div class="rule model-card" data-claude-card><div class="h"><b>Claude (Claude Code CLI)</b><span class="tag">CLI</span></div>
    <div class="b">Có cả token và API key thì dùng API key. Không nhập gì thì dùng đăng nhập Claude của máy như cũ. Có hiệu lực từ lượt chạy kế tiếp.</div>
    ${tokenBox}${keyBox}</div>`;
}

// Where the catalog's prices come from, with "Cập nhật danh mục" (the only time the office calls models.dev, CD-1).
export function catalogBar(summary) {
  const when = summary.updated ? `cập nhật ${esc(summary.updated.slice(0, 10))}` : "bản chụp trong repo";
  return `<div class="opts" data-catalog-bar><span class="rev">Giá và context từ models.dev (${when}, ${summary.providers} nhà cung cấp, ${summary.models} model)</span>
    <button class="btn small" data-catalog-update>Cập nhật danh mục</button></div>
    <div class="card-error" role="alert" data-catalog-error hidden></div>`;
}
