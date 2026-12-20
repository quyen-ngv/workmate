// The model picker of Settings › AI, the new-task form, a ticket's Model sheet and the team form (AO-72), without the
// DOM (tests/js/picker.test.mjs). The list is what the office already knows: the Claude models, Kiro's, and the models
// of each model provider connection (AO-69: use "openai_compatible", config.models, chain "<connection id>:<model>").

import { icon } from "./icons.js";

export const PROVIDER_USE = "openai_compatible";
export const READY = "đã cấu hình";
export const NO_TOOLS = "không có tool calling";
const KIND_LABEL = { api: "API", cli: "CLI", local: "local" };
const CLAUDE = [
  { value: "sonnet", name: "Claude Sonnet", note: "khuyên dùng" },
  { value: "opus", name: "Claude Opus", note: "mạnh nhất, tốn hơn" },
  { value: "haiku", name: "Claude Haiku", note: "nhanh, rẻ" },
];
const LOCAL_HOST = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:|\/|$)/i;

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

export function isLocal(baseUrl) {
  return LOCAL_HOST.test(String(baseUrl || ""));
}

// Whether a provider connection can run a turn now, and if not why (AO-72 BR-2).
export function providerState(connection) {
  const local = isLocal(connection.config?.base_url);
  if (!connection.enabled) return "đang tắt";
  if (connection.health?.state === "error") return local ? "local không chạy" : "lỗi kết nối";
  if (!local && (!connection.secret_ref || connection.health?.state === "unconfigured")) return "thiếu key";
  return READY;
}

function claudeGroup() {
  const models = CLAUDE.map((m) => ({ ...m, label: `${m.name} (${m.note})`, tools: true, vision: true, reasoning: true }));
  return { id: "anthropic", title: "Anthropic", kind: "cli", state: READY, connection: null, models };
}

function kiroGroup(ai) {
  const named = (ai?.kiro?.models || []).map((m) => ({
    value: `kiro:${m.value}`, name: `Kiro · ${m.name}`, label: `Kiro · ${m.name}${m.name !== m.value ? ` (${m.value})` : ""}`, tools: true,
  }));
  const models = [{ value: "kiro", name: "Kiro", label: "Kiro CLI · model mặc định của Kiro", tools: true }, ...named];
  return { id: "kiro", title: "Kiro", kind: "cli", state: READY, connection: null, models };
}

// A provider's models with the facts in force (AO-101): what a person said, the models.dev catalog filling the rest.
function providerGroup(connection) {
  const models = Object.entries(connection.models_effective || connection.config?.models || {}).map(([id, info]) => ({
    value: `${connection.id}:${id}`, name: id, label: `${connection.id} · ${id}`, contextWindow: info.context_window ?? null,
    inputPrice: info.input_price ?? null, outputPrice: info.output_price ?? null, tools: info.tools !== false, vision: Boolean(info.vision), reasoning: Boolean(info.reasoning),
  }));
  const kind = isLocal(connection.config?.base_url) ? "local" : "api";
  return { id: connection.id, title: connection.id, kind, state: providerState(connection), connection: connection.id, models };
}

// Every group of models: Anthropic, Kiro, then one group per model provider connection. `adapters` is GET /api/connections.
export function modelCatalog(ai, adapters) {
  const providers = (adapters || []).find((a) => a.name === PROVIDER_USE)?.connections || [];
  return [claudeGroup(), kiroGroup(ai), ...providers.map(providerGroup)];
}

// The groups with only the models whose name or id holds `query` (any case); a group left empty is dropped.
export function filterCatalog(groups, query) {
  const q = String(query || "").trim().toLowerCase();
  if (!q) return groups;
  return groups
    .map((g) => ({ ...g, models: g.models.filter((m) => m.name.toLowerCase().includes(q) || m.value.toLowerCase().includes(q)) }))
    .filter((g) => g.models.length);
}

export function groupTitle(group) {
  return `${group.title} · ${KIND_LABEL[group.kind] || group.kind}`;
}

// The <option>s of a model <select>: one <optgroup> per provider; a model that cannot run now is disabled with its reason.
// `follow` labels a first "" option (no choice). A current model the list does not hold stays first, as it is.
export function catalogOptions(groups, current, follow) {
  const option = (value, label, extra = "") => `<option value="${esc(value)}" ${value === current ? "selected" : ""} ${extra}>${esc(label)}</option>`;
  const known = !current || groups.some((g) => g.models.some((m) => m.value === current));
  const head = (follow ? option("", follow) : "") + (known ? "" : option(current, current));
  return head + groups.map((g) => `<optgroup label="${esc(groupTitle(g))}">${g.models.map((m) =>
    (g.state === READY ? option(m.value, optionLabel(m)) : option(m.value, `${optionLabel(m)} (${g.state})`, "disabled"))).join("")}</optgroup>`).join("");
}

// A model's line in a <select> (AO-101 AC-15): its price per 1M when known, and a warning when it has no tool calling.
function optionLabel(m) {
  const price = m.inputPrice == null || m.outputPrice == null ? "" : ` · ${priceText(m)}`;
  return `${m.label}${price}${m.tools ? "" : ` · ${NO_TOOLS}`}`;
}

function tokensShort(n) {
  return n >= 1_000_000 ? `${Math.round(n / 100_000) / 10}M` : `${Math.round(n / 1000)}k`;
}

function priceText(m) {
  if (m.inputPrice == null || m.outputPrice == null) return "giá —";
  return `$${m.inputPrice} / $${m.outputPrice} mỗi 1M`;
}

function modelRow(group, m, current) {
  const ready = group.state === READY;
  const tags = [["tools", "tool"], ["vision", "vision"], ["reasoning", "reasoning"]].filter(([k]) => m[k]).map(([, label]) => `<span class="tag">${label}</span>`).join("");
  const facts = `<span class="rev">${m.contextWindow ? `${tokensShort(m.contextWindow)} context` : "context —"} · ${priceText(m)}</span>`;
  const why = (m.tools ? "" : `<span class="chip warn">${NO_TOOLS}</span>`) + (ready ? "" : `<span class="chip bad">${esc(group.state)}</span>`);
  const connect = !ready && group.connection ? `<button class="btn small" data-model-connect="${esc(group.connection)}">${icon("link")} Kết nối</button>` : "";
  return `<li class="model-row ${ready ? "" : "off"} ${m.value === current ? "on" : ""}">
    <button class="model-pick" data-model-pick="${esc(m.value)}" ${ready ? "" : "disabled"}><b>${esc(m.name)}</b> <code>${esc(m.value)}</code> ${facts} ${tags}</button>${why}${connect}</li>`;
}

// A search that matches no model offers it as a Kiro model id (AO-103): what the free "Hoặc model Kiro khác" box gave.
export function kiroIdRow(groups, query) {
  const id = String(query || "").trim().replace(/^kiro:/, "");
  if (!id || /\s/.test(id) || filterCatalog(groups, query).length) return "";
  const value = `kiro:${id}`;
  return `<div class="model-kiro-id"><button class="model-pick" data-model-pick="${esc(value)}">Dùng id Kiro <code>${esc(value)}</code></button></div>`;
}

// The list of the picker's panel: a heading per provider with its kind, each model with context window, price and tags.
export function catalogList(groups, current) {
  if (!groups.length) return `<div class="empty">Không có model khớp</div>`;
  return groups.map((g) => `<section class="model-group"><h4>${esc(groupTitle(g))}</h4><ul>${g.models.map((m) => modelRow(g, m, current)).join("")}</ul></section>`).join("");
}
