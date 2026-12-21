// Team copilot UI: teams and tickets on the left (herdr-like), tabs on top, one or two ticket panes, and a side
// panel with Files / Changes / Dossier / Nguồn / Rules / Access. Everything is live through the office's WebSocket.

import { answeredText, cardList, inboxTickets, sideOrder, systemLine } from "./cards.js";
import { icon } from "./icons.js";
import { mountIde } from "./ide.js";
import { ciLink, ciView } from "./ci.js";
import { addUsage, dueText, lineText, nextWaiting, nowText, quotaText, restartHoldText, restartView, slotsText, waitView, waitingOf } from "./live.js";
import { globList, ruleFiles, withFiles, withPaths } from "./rules.js";
import { priorityLabel, priorityOptions } from "./priority.js";
import { reasonRows, ticketRows } from "./waits.js";
import { cacheHitText, formatCost, isUnmeasured, usageText } from "./usage.js";
import { catalogList, catalogOptions, filterCatalog, kiroIdRow, modelCatalog, PROVIDER_USE } from "./picker.js";
import { HIDDEN_KEY, runnableModel, showWelcome, welcomeSteps } from "./onboarding.js";
import { catalogBar, claudeCard, cliCard, localBody, localCard, templateBody, templateCard } from "./providers.js";

const HEADERS = { "X-Requested-With": "minions", "Content-Type": "application/json" };
const icons = (names) => Object.fromEntries(Object.entries(names).map(([k, name]) => [k, icon(name)]));
const ICON = icons({  // the icon of a timeline line, by its kind
  narration: "chat-bubble-bottom-center-text", thinking: "light-bulb", read: "book-open", search: "magnifying-glass", source: "globe-alt",
  edit: "pencil", command: "command-line", office: "building-office", question: "question-mark-circle", step: "check-circle", check: "check",
  deviation: "arrow-uturn-right", stage: "flag", usage: "clock", health: "exclamation-triangle", error: "x-circle", rule: "scale",
  compacted: "arrows-pointing-in",
});
const STATUS_LABEL = {
  not_started: "chưa bắt đầu", queued: "đang xếp hàng", working: "đang làm", needs_you: "cần người", waiting_external: "chờ bên ngoài",
  paused: "tạm dừng", in_line: "xếp hàng", blocked: "bị chặn", failed: "lỗi", idle: "đang chờ", done: "xong", cancelled: "đã huỷ",
  waiting_network: "chờ mạng", waiting_quota: "chờ hạn mức AI",
};
// What a status dot means, on hover: waiting in line says its place (grey), never "bị chặn" (red).
function dotTitle(t) {
  if (t.status === "in_line") return t.queue_position ? `xếp hàng #${t.queue_position}` : "xếp hàng";
  if (t.status === "working") return "đang chạy";
  if (t.status === "waiting_network" || t.status === "waiting_quota") return t.status_label || STATUS_LABEL[t.status];
  return STATUS_LABEL[t.status] || t.status || "";
}
// The office's own label says more than the status name: what the ticket waits for, or when it retries (AO-36, AO-79);
// a ticket without a workflow has no step to tell, so its label says whether it runs or waits for a person (AO-92).
function labelSaysMore(t) {
  return Boolean(t.waiting_for) || t.status === "waiting_network" || t.status === "waiting_quota" || t.stage === null;
}

const state = {
  board: { teams: [], tickets: [], needs_you: 0, closed_count: 0, done_count: 0, cancelled_count: 0 },
  closed: { open: false, items: [], has_more: false, loading: false }, // "Đã xong" section: loaded only when opened
  cancelled: { open: false, items: [], has_more: false, loading: false }, // "Đã huỷ" section: folded, loaded when opened
  scheduledOpen: false, // "Đang hẹn" section (AO-92): folded until opened; its tickets come with the board
  open: JSON.parse(localStorage.getItem("ao.open") || "[]"),
  focus: localStorage.getItem("ao.focus") || null,
  split: localStorage.getItem("ao.split") === "1",
  docTab: {},  // ticket key → the document shown in the Dossier pane
  chat: { conv: null, ai: null, messages: [], pending: [], thinking: false },  // the start chat with the office AI
  side: localStorage.getItem("ao.side") || "files",
  details: {}, // key → {ticket, stage, detail}
  drafts: {}, // proposal card id → the person's choices per proposed ticket (kept across re-renders)
  cardDrafts: {}, // any other card id → what the person entered on it (note, reasons, tasks, remarks, open parts)
  // Cards answered on this page (AO-38): id → {key, item, label, who, folded}. Kept until the page reloads or the
  // ticket's tab closes; never sent to the server.
  answered: {},
  sending: {}, // card id → {key, item} while its answer is on the way: it keeps its place and nothing on it is pressed
  cardOrder: {}, // pane key → the card ids it showed last: cards keep their places, new ones go last
  overCards: null, // pane key whose cards the mouse is on: their box keeps its height, an answered card stays unfolded
  sideShown: [], // ticket keys of the VIỆC list in the order last drawn
  overSide: false, // the mouse is on the sidebar: the VIỆC list keeps that order
  steer: {}, // ticket key → text being typed in the composer
  bypass: {}, // ticket key → the open inline form: {waive: check id, text} or {force: true, status, text}
  tl: {}, // ticket key → "all" | "history" (what the timeline shows)
  docAlerts: {}, // ticket key → approved documents that just stopped matching (bus event doc.state)
  // The name this browser acts as (set by clicking the name in the sidebar). Unset: the machine's owner ("user").
  // A label for the history, not authentication: anyone may approve anything, and who did is recorded.
  me: localStorage.getItem("minions.name") || "user",
  acts: {}, // run id → activities
  views: {}, // "run:call" → the opened view under an activity line
  runTicket: {}, // run id → ticket key
  restart: null, // GET /api/restart: a restart a person asked for, waiting for the runs in progress (AO-41)
  sideQuery: "", // what the VIỆC list is filtered by (ticket key or title, AO-72)
  paneErrors: {}, // ticket key → why its pane could not load (shown with "Thử lại")
  retrySheet: null, // loads the sheet page that failed again
};

// Something that loads (AO-72 AC-11): a loading line first, the error with "Thử lại" when the API fails.
const loadingState = (text = "Đang tải…") => `<div class="empty" role="status" aria-live="polite">${icon("arrow-path")} ${esc(text)}</div>`;
const errorState = (error, retryAttr) => `<div class="empty state-error" role="alert">${icon("exclamation-triangle", "bad")} ${esc(plainError(error?.message || error))}
  <button class="btn small" ${retryAttr}>Thử lại</button></div>`;

// ---- helpers -------------------------------------------------------------------------------------------------

const $ = (sel, root = document) => root.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts = {}) {
  const headers = { ...HEADERS, ...(state.me !== "user" ? { "X-Minions-Name": encodeURIComponent(state.me) } : {}) };
  const res = await fetch(path, { credentials: "same-origin", headers, ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (res.status === 401) { location.href = "/"; throw new Error("not signed in"); }
  const text = await res.text();
  const data = text && (res.headers.get("content-type") || "").includes("json") ? JSON.parse(text) : text;
  if (!res.ok) {
    const err = new Error((data && (data.error || (typeof data.detail === "string" ? data.detail : null))) || res.statusText);
    err.status = res.status;
    throw err;
  }
  return data;
}

function toast(text, err = false) {
  const el = document.createElement("div");
  el.className = "toast" + (err ? " err" : "");
  el.textContent = text;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), err ? 7000 : 3500);
}

async function act(fn) {
  try { await fn(); } catch (e) { toast(e.message || String(e), true); }
}

function ago(ts) {
  if (!ts) return "";
  const s = Math.max(0, (Date.now() - new Date(ts).getTime()) / 1000);
  if (s < 60) return "<1m";
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

// Runs of a model provider that reported no tokens or has no price (AO-69): their 0 is not shown as a measure.
function unmeasuredNote(u) {
  return u?.unmeasured_runs && !isUnmeasured(u) ? ` · ${u.unmeasured_runs} run token/chi phí không đo được` : "";
}

const fmtTime = (ts) => (ts ? new Date(ts).toLocaleString("vi-VN", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "");
const meName = () => (state.me === "user" ? "Owner" : state.me);
// A server message for a person: no finding hashes ("[x1f0a9c2] ") in it.
const plainError = (text) => String(text || "Không thực hiện được").replace(/\[[0-9a-fx]{6,}\]\s*/g, "");

// ---- markdown: a small, safe renderer for the office's documents (no library) -----------------------------------------
// Every piece of text goes through esc(); the only tags written are the ones built here. Links: http/https only.

const MD_ITEM = /^\s*(?:\*\*|__)?([A-Z]{1,6}-\d+(?:\.\d+)*)(?![\w-])/; // an item id at the start of a heading or a list line
const MD_REF = /^(?:([A-Z][A-Z0-9]*-\d+)\/)?([A-Z]{1,6}-\d+(?:\.\d+)*)$/; // "REQ-1", "AO-4/REQ-2"
const MD_LIST = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;

function mdInline(raw) {
  const keep = [];
  const stash = (html) => { keep.push(html); return `\u0000${keep.length - 1}\u0000`; };
  let s = String(raw).replace(/`([^`]+)`/g, (_, c) => stash(`<code>${esc(c)}</code>`));
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, t, u) => stash(`<a href="${esc(u)}" target="_blank" rel="noreferrer noopener">${esc(t)}</a>`));
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<>"')]+)/g, (_, pre, u) => pre + stash(`<a href="${esc(u)}" target="_blank" rel="noreferrer noopener">${esc(u)}</a>`));
  s = esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/__(.+?)__/g, "<b>$1</b>")
    .replace(/(^|[^\w*])\*([^*\s][^*]*?)\*(?!\w)/g, "$1<i>$2</i>").replace(/(^|[^\w])_([^_\s][^_]*?)_(?!\w)/g, "$1<i>$2</i>");
  return s.replace(/\u0000(\d+)\u0000/g, (_, n) => keep[Number(n)] || "");
}

// "Truy vết: AC-1.1, AO-4/REQ-2" → links to the items; "Nguồn: repo:path:10-20" → buttons that open the source viewer.
function mdSpecial(raw, ctx) {
  const m = /^\s*(?:[-*]\s+)?(Truy vết|Thay đổi|Nguồn)\s*:\s*(.+)$/.exec(raw);
  if (!m) return null;
  const parts = m[2].split(/[,;]/).map((x) => x.trim()).filter(Boolean).map((token) => {
    if (m[1] !== "Nguồn") {
      const ref = MD_REF.exec(token);
      return ref ? `<a href="#" class="idref" data-goto="${esc(ref[2])}" data-goto-ticket="${esc(ref[1] || "")}" data-goto-from="${esc(ctx.key || "")}">${esc(token)}</a>` : mdInline(token);
    }
    if (/^https?:\/\//.test(token) || !ctx.key || /\s/.test(token)) return mdInline(token);
    const loc = /^(.*?)(?::(\d+)(?:-(\d+))?|#L(\d+)(?:-L?(\d+))?)?$/.exec(token);
    const from = loc[2] || loc[4];
    const to = loc[3] || loc[5];
    const path = /^[\w.-]+:[^\\/]/.test(loc[1]) ? loc[1].slice(loc[1].indexOf(":") + 1) : loc[1]; // "repo:path" → path
    if (!/[\\/.]/.test(path)) return mdInline(token); // a ticket key or a word, not a file
    return `<a href="#" class="src-btn" data-src-file="${esc(path)}" data-src-key="${esc(ctx.key)}" data-src-loc="${from ? esc(`:${from}${to ? `-${to}` : ""}`) : ""}" title="Mở file ở đúng dòng">${icon("document-text")} ${esc(token)}</a>`;
  });
  return `<span class="md-key">${esc(m[1])}:</span> ${parts.join(", ")}`;
}

// ctx.key: the ticket the document belongs to (needed by "Nguồn" buttons and by links to items of another ticket).
function md(text, ctx = {}) {
  const lines = String(text || "").replace(/\u0000/g, "").split("\n");
  const out = [];
  const rich = (raw) => mdSpecial(raw, ctx) ?? mdInline(raw);
  const anchor = (raw) => { const m = MD_ITEM.exec(raw); return m ? ` data-anchor="${esc(m[1])}"` : ""; };
  const indent = (l) => l.match(/^\s*/)[0].replace(/\t/g, "    ").length;
  const isBlock = (l) => /^\s*```/.test(l) || /^#{1,6}\s/.test(l) || /^\s*\|/.test(l) || MD_LIST.test(l);
  let i = 0;

  function list(start) {
    const first = MD_LIST.exec(lines[start]);
    const base = indent(lines[start]);
    const ordered = /\d/.test(first[2]);
    let html = ordered ? `<ol start="${parseInt(first[2], 10)}">` : "<ul>";
    let at = start;
    while (at < lines.length) {
      const m = MD_LIST.exec(lines[at]);
      if (!m || indent(lines[at]) !== base || /\d/.test(m[2]) !== ordered) break;
      const box = /^\[( |x|X)\]\s+(.*)$/.exec(m[3]);
      let body = box ? `${icon(box[1] === " " ? "stop" : "check-circle")} ${rich(box[2])}` : rich(m[3]);
      const mark = anchor(m[3]);
      at++;
      while (at < lines.length) {
        const l = lines[at];
        if (!l.trim()) {
          let next = at + 1;
          while (next < lines.length && !lines[next].trim()) next++;
          const more = next < lines.length && (indent(lines[next]) > base || (MD_LIST.test(lines[next]) && indent(lines[next]) === base));
          if (!more) break;
          at = next;
          if (indent(lines[at]) <= base) break; // the next item of this list, after a blank line
          continue;
        }
        const sub = MD_LIST.exec(l);
        if (sub && indent(l) > base) { const [inner, next] = list(at); body += inner; at = next; continue; }
        if (sub || indent(l) <= base) break;
        body += `<br>${rich(l.trim())}`;
        at++;
      }
      html += `<li${mark}>${body}</li>`;
    }
    return [html + (ordered ? "</ol>" : "</ul>"), at];
  }

  while (i < lines.length) {
    const raw = lines[i];
    if (/^\s*```/.test(raw)) {
      const code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      i++;
      out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`);
    } else if (!raw.trim()) {
      i++;
    } else if (/^(#{1,6})\s+/.test(raw)) {
      const h = /^(#{1,6})\s+(.*?)\s*#*$/.exec(raw);
      out.push(`<h${h[1].length}${anchor(h[2])}>${mdInline(h[2])}</h${h[1].length}>`);
      i++;
    } else if (/^\s*\|/.test(raw)) {
      const rows = [];
      for (; i < lines.length && /^\s*\|/.test(lines[i]); i++) rows.push(lines[i].trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim()));
      const head = rows.length > 1 && rows[1].every((c) => /^:?-{2,}:?$/.test(c)) ? rows[0] : null;
      const body = head ? rows.slice(2) : rows;
      out.push(`<table class="md">${head ? `<thead><tr>${head.map((c) => `<th>${mdInline(c)}</th>`).join("")}</tr></thead>` : ""}<tbody>${body.map((r) => `<tr>${r.map((c) => `<td>${mdInline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
    } else if (MD_LIST.test(raw)) {
      const [html, next] = list(i);
      out.push(html);
      i = next;
    } else if (/^\s*(-{3,}|\*{3,})\s*$/.test(raw)) {
      out.push("<hr>");
      i++;
    } else {
      const para = [];
      for (; i < lines.length && lines[i].trim() && !(para.length && isBlock(lines[i])); i++) para.push(rich(lines[i]));
      out.push(`<p>${para.join("<br>")}</p>`);
    }
  }
  return out.join("\n");
}

function save() {
  localStorage.setItem("ao.open", JSON.stringify(state.open));
  localStorage.setItem("ao.focus", state.focus || "");
  localStorage.setItem("ao.split", state.split ? "1" : "0");
  localStorage.setItem("ao.side", state.side || "");
}

// ---- data ----------------------------------------------------------------------------------------------------

async function loadBoard() {
  [state.board, state.restart] = await Promise.all([api(`/api/board?viewer=${encodeURIComponent(state.me)}`), api("/api/restart")]);
  renderSidebar();
  renderTabs();
}

// The section of closed tickets of one kind: "done" → "Đã xong", "cancelled" → "Đã huỷ".
const closedBox = (kind) => (kind === "cancelled" ? state.cancelled : state.closed);

// One page of done or cancelled tickets (offset 0 starts over).
const closedSeq = { done: 0, cancelled: 0 };
// Only the latest call applies its page: an older one ("Xem thêm" overtaken by a reload) is dropped.
async function loadClosed(offset = 0, kind = "done") {
  const box = closedBox(kind);
  const seq = ++closedSeq[kind];
  box.loading = true;
  renderSidebar();
  try {
    const page = await api(`/api/board?closed=true&kind=${kind}&limit=20&offset=${offset}`);
    if (seq !== closedSeq[kind]) return;
    box.items = offset ? [...box.items, ...page.tickets] : page.tickets;
    box.has_more = page.has_more;
    Object.assign(state.board, { closed_count: page.closed_count, done_count: page.done_count, cancelled_count: page.cancelled_count });
  } finally {
    if (seq === closedSeq[kind]) {
      box.loading = false;
      renderSidebar();
    }
  }
}

// Reload the closed sections that are open (a ticket may just have closed or reopened).
async function reloadClosed() {
  for (const kind of ["done", "cancelled"]) if (closedBox(kind).open) await loadClosed(0, kind);
}

// An IDE tab ("ide:project:<id>" / "ide:ticket:<KEY>") sits among the ticket tabs (ide.js draws it).
const IDE = "ide:";
const isIde = (key) => String(key || "").startsWith(IDE);
const ides = new Map();  // tab key → the mounted IDE (kept while its pane element lives)

function openIde(ref) {
  const key = IDE + ref;
  if (!state.open.includes(key)) state.open.push(key);
  state.focus = key;
  save();
  renderTabs();
  renderPanes();
}

function renderIde(key, el) {
  // Each IDE keeps its own element: switching tabs moves it back in, open files and unsaved edits stay.
  let entry = ides.get(key);
  if (!entry) {
    const box = document.createElement("div");
    box.className = "ide-box";
    box.innerHTML = `<div class="empty">Đang mở…</div>`;
    entry = { box, ide: mountIde(box, key.slice(IDE.length), { api, toast, esc, titled: () => renderTabs() }) };
    ides.set(key, entry);
    entry.ide.start().catch((e) => { box.innerHTML = `<div class="empty">${esc(plainError(e.message))}</div>`; });
  }
  if (entry.box.parentElement !== el) el.replaceChildren(entry.box);
}

async function loadTicket(key) {
  if (isIde(key)) return;
  let detail, stage;
  try {
    [detail, stage] = await Promise.all([api(`/api/tickets/${key}`), api(`/api/tickets/${key}/stage`).catch(() => null)]);
  } catch (e) {
    if (e.status !== 404) throw e;
    // the ticket no longer exists: drop its tab (closed tickets keep theirs)
    state.open = state.open.filter((k) => k !== key);
    if (state.focus === key) state.focus = state.open[0] || null;
    delete state.details[key];
    save();
    renderTabs();
    return;
  }
  state.details[key] = { detail, stage };
  // a card that was answered or is gone: what was typed on it is dropped
  const open = new Set((detail.pending || []).map((p) => p.id));
  for (const [id, draft] of Object.entries(state.cardDrafts)) if (draft.ticket === key && !open.has(id)) delete state.cardDrafts[id];
  const runs = (detail.runs || []).slice(0, 4).reverse();
  for (const run of runs) {
    state.runTicket[run.id] = key;
    state.acts[run.id] = await api(`/api/runs/${run.id}/activities`);
  }
}

// Name, status and id of an open ticket: from the board, else the closed list, else its loaded detail.
function ticketInfo(key) {
  const item = state.board.tickets.find((t) => t.ticket === key) || [...state.closed.items, ...state.cancelled.items].find((t) => t.ticket === key);
  if (item) return item;
  const t = state.details[key]?.detail.ticket;
  return t ? { id: t.id, ticket: t.key, title: t.title, status: t.status } : null;
}

// ---- sidebar -------------------------------------------------------------------------------------------------

// "Đã xong (N)" lists done tickets only; "Đã huỷ (N)" its own section, folded until opened (AO-15).
function closedSection(kind, count) {
  const box = closedBox(kind);
  if (!count) return "";
  return `
      <button class="side-title closed-head" data-closed-toggle="${kind}" aria-expanded="${box.open}">${icon(box.open ? "chevron-down" : "chevron-right")} ${kind === "cancelled" ? "Đã huỷ" : "Đã xong"} (${count})</button>
      ${box.open ? `
        ${box.items.map((t) => `
          <button class="tk closed ${state.focus === t.ticket ? "on" : ""}" data-open="${esc(t.ticket)}" title="${esc(t.title)}">
            <span class="dot ${esc(t.ticket_status)}" title="${esc(STATUS_LABEL[t.ticket_status] || t.ticket_status)}"></span>
            <span class="col"><span class="name">${esc(t.title)}</span><span class="sub">${esc(t.ticket)} · ${esc(t.stage_title)}</span></span>
            ${t.ticket_status === "cancelled" ? `<span class="tag-cancelled">đã huỷ</span>` : `<span class="meta">${ago(t.updated_at)}</span>`}
          </button>`).join("")}
        ${box.loading ? `<div class="empty">Đang tải…</div>` : ""}
        ${box.has_more && !box.loading ? `<button class="btn small closed-more" data-closed-more="${kind}">Xem thêm</button>` : ""}` : ""}`;
}

// "Đang hẹn (N)": tickets without a workflow that only wait for their date, folded until opened (AO-92 BR-3).
function scheduledSection() {
  const items = state.board.scheduled || [];
  if (!items.length) return "";
  const open = state.scheduledOpen;
  return `
      <button class="side-title closed-head" data-scheduled-toggle aria-expanded="${open}">${icon(open ? "chevron-down" : "chevron-right")} Đang hẹn (${items.length})</button>
      ${open ? items.map((t) => `
        <button class="tk closed ${state.focus === t.ticket ? "on" : ""}" data-open="${esc(t.ticket)}" title="${esc(t.title)}">
          <span class="dot not_started" title="${esc(dueText(t.due_at))}"></span>
          <span class="col"><span class="name">${esc(t.title)}</span><span class="sub">${esc(t.ticket)} · ${esc(dueText(t.due_at))}</span></span>
        </button>`).join("") : ""}`;
}

// "Đang chạy n/m" (AO-92 BR-4): a click lists the ticket of each run, even one not on VIỆC.
function slotsLine() {
  const slots = state.board.slots;
  if (!slots) return "";
  return `<button class="slots-line" data-slots title="Các lượt đang chạy">${icon("play")} ${esc(slotsText(slots))}</button>`;
}

function openSlots() {
  const runs = state.board.slots?.runs || [];
  sheet(slotsText(state.board.slots), runs.length
    ? `<ul class="self-list">${runs.map((r) => `<li><button class="link" data-open="${esc(r.ticket)}">${esc(r.ticket)}</button> ${esc(r.title)}</li>`).join("")}</ul>`
    : `<div class="empty">Không có lượt ticket nào đang chạy.</div>`);
}

// A working ticket's dot turns to the warning colour while its run waits too long for a tool (tickNow, AO-16 AC-2).
function dotWait(t) {
  return t.status === "working" && t.waiting ? t.waiting : null;
}

function dotWarn(t) {
  const wait = dotWait(t);
  return wait && waitView(wait.tool, wait.since).level === "warn" ? " warn" : "";
}

function dotWaitAttrs(t) {
  const wait = dotWait(t);
  return wait ? ` data-wait-tool="${esc(wait.tool)}" data-wait-since="${esc(wait.since)}"` : "";
}

// The office waits for the runs in progress before it restarts (AO-41): what is left and the buttons.
function restartLine() {
  const { line } = restartView(state.restart);
  if (!line) return "";
  return `<div class="restart-line"><span>${icon("clock")} ${esc(line.text)}</span>
    ${line.buttons.map((b) => `<button class="btn small" data-restart-cmd="${esc(b.cmd)}">${esc(b.label)}</button>`).join("")}</div>`;
}

// New ticket runs wait for the AI quota (AO-79): said once for the whole page, so a held office never looks stuck.
function quotaLine() {
  const text = quotaText(state.board.quota_hold);
  return text ? `<div class="quota-line">${icon("clock")} ${esc(text)}</div>` : "";
}

// New ticket runs wait for the restart on a merged change of the office's code (AO-83), like the quota band.
function restartHoldLine() {
  const text = restartHoldText(state.board.restart_hold);
  return text ? `<div class="quota-line">${icon("clock")} ${esc(text)}</div>` : "";
}

// The pages of the sidebar's foot: page, name (tooltip and aria-label), icon. One row of icons (AO-103 AC-10).
const FOOT_PAGES = [["inbox", "Cần tôi", "hand-raised"], ["metrics", "Số đo", "chart-bar"], ["rules", "Rules", "scale"], ["kb", "Kiến thức", "academic-cap"],
  ["connections", "Kết nối", "link"], ["standard", "Chuẩn tài liệu", "clipboard-document-check"], ["setup", "Cài đặt", "cog-6-tooth"]];

function renderSidebar() {
  const { closed_count } = state.board;
  const needsYou = inboxTickets(state.board.tickets).length;  // the number "Cần tôi" lists (AO-52)
  // the mouse is on the list: rows keep their places (a click lands on the ticket aimed at), their dots still change
  const ordered = sideOrder(state.overSide ? state.sideShown : null, state.board.tickets);
  state.sideShown = ordered.map((t) => t.ticket);
  const query = state.sideQuery.trim().toLowerCase();
  const tickets = query ? ordered.filter((t) => `${t.ticket} ${t.title}`.toLowerCase().includes(query)) : ordered;
  const searching = document.activeElement?.matches?.("[data-side-q]");  // the list redraws while people type
  const scroll = $(".side-scroll", $("#sidebar"))?.scrollTop || 0;
  const closedSections = closedSection("done", state.board.done_count) + closedSection("cancelled", state.board.cancelled_count);
  // tickets waiting in the backlog (e.g. created from a proposal card): "Bắt đầu" runs their suggested workflow
  const backlog = state.board.backlog || [];
  const backlogSection = state.board.backlog_count ? `
      <div class="side-title">Backlog (${state.board.backlog_count})</div>
      ${backlog.map((t) => `
        <div class="tk backlog" title="${esc(t.title)}">
          <span class="dot backlog"></span>
          <span class="col"><span class="name">${esc(t.title)}</span><span class="sub">${esc(t.ticket)} · ${esc(t.template)}${t.blockers.length ? ` · chờ ${esc(t.blockers.join(", "))}` : ""}</span></span>
          <button class="btn small" data-backlog-start="${esc(t.ticket)}" title="Chạy quy trình ${esc(t.template)}">Bắt đầu</button>
        </div>`).join("")}` : "";
  $("#sidebar").innerHTML = `
    <div class="brand"><img class="logo" src="/static/team/logo.svg" alt=""> Minions
      ${needsYou ? `<span class="badge" title="Việc đang chờ bạn">${needsYou} cần bạn</span>` : ""}</div>
    ${restartLine()}
    ${restartHoldLine()}
    ${quotaLine()}
    ${slotsLine()}
    <div class="side-scroll">
      <button class="space chat-home ${state.focus ? "" : "on"}" data-chat-home><span class="ico">${icon("chat-bubble-left-right")}</span><span class="name">Trò chuyện với ${esc(state.chat.ai?.name || "Minions")}</span>${state.chat.pending.length ? `<span class="badge">${state.chat.pending.length}</span>` : ""}</button>
      <div class="side-title">Việc <button data-new title="Việc mới (n)" aria-label="Việc mới">${icon("plus")}</button></div>
      <div class="side-search"><input type="search" data-side-q value="${esc(state.sideQuery)}" placeholder="Tìm việc theo mã hoặc tiêu đề (/)" aria-label="Tìm việc theo mã hoặc tiêu đề"></div>
      ${tickets.map((t) => `
          <button class="tk ${state.focus === t.ticket ? "on" : ""}" data-open="${esc(t.ticket)}" title="${esc(t.title)}">
            <span class="dot ${esc(t.status)}${dotWarn(t)}" title="${esc(dotTitle(t))}"${dotWaitAttrs(t)}></span>
            <span class="col"><span class="name">${esc(t.title)}</span>
              <span class="sub">${esc(t.ticket)} · ${esc(t.stage_title)}${labelSaysMore(t) ? " · " + esc(t.status_label) : t.doing ? " · " + esc(t.doing) : ""}</span></span>
            ${t.needs_viewer ? `<span class="badge">Cần bạn</span>` : `<span class="meta">${ago(t.activity?.at || t.updated_at)}</span>`}
          </button>`).join("") || (query ? `<div class="empty">Không có việc khớp "${esc(state.sideQuery.trim())}".</div>`
            : closed_count ? `<div class="empty">Không có việc đang làm.</div>` : `<div class="empty">Chưa có việc. Bấm + để giao việc cho AI.</div>`)}
      ${scheduledSection()}
      ${backlogSection}
      ${closedSections}
    </div>
    <div class="side-foot">
      <button class="me" data-me title="Tên ghi vào lịch sử cho thao tác trên trình duyệt này. Bấm để đổi (để trống = Owner, chủ máy).">${icon("user-circle")} ${esc(meName())}${state.me === "user" ? " (chủ máy)" : ""}</button>
      <nav class="side-nav" aria-label="Trang">${FOOT_PAGES.map(([page, label, ic]) => `<button data-page="${page}" title="${esc(label)}" aria-label="${esc(label)}">${icon(ic)}${
        page === "inbox" && needsYou ? `<span class="badge">${needsYou}</span>` : ""}</button>`).join("")}</nav>
    </div>`;
  $(".side-scroll", $("#sidebar")).scrollTop = scroll;
  if (searching) {
    const box = $("[data-side-q]");
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  }
}

// The first load of the board: its loading line, or the error with "Thử lại" (AO-72 AC-11).
async function firstBoard() {
  $("#sidebar").innerHTML = loadingState("Đang tải việc…");
  try {
    await loadBoard();
    return true;
  } catch (e) {
    $("#sidebar").innerHTML = errorState(e, 'data-retry="board"');
    return false;
  }
}

// A ticket's pane: its details, or why they could not load (AO-72 AC-11).
async function loadPane(key) {
  try {
    await loadTicket(key);
    delete state.paneErrors[key];
  } catch (e) {
    state.paneErrors[key] = e.message || String(e);
  }
  renderPanes();
}

// A sheet page that reads the office first (Kết nối, Số đo): loading, then the page or its error with "Thử lại".
async function loadSheet(title, page) {
  state.retrySheet = () => loadSheet(title, page);
  sheet(title, loadingState());
  try {
    await page();
  } catch (e) {
    sheet(title, errorState(e, 'data-retry="sheet"'));
  }
}

// Keyboard shortcuts (AO-72 Q5): never while the cursor is in a field, so the keys still type there.
const SHORTCUTS = [["/", "Vào ô tìm việc"], ["n", "Giao việc mới"], ["?", "Mở bảng phím tắt này"], ["Enter", "Gửi (ô chat, ô chỉ dẫn)"], ["Shift+Enter", "Xuống dòng"], ["Esc", "Đóng trang đang mở"]];

function pageShortcuts() {
  sheet("Phím tắt", `<table class="list"><tr><th>Phím</th><th>Việc</th></tr>
    ${SHORTCUTS.map(([key, what]) => `<tr><td><kbd>${esc(key)}</kbd></td><td>${esc(what)}</td></tr>`).join("")}</table>
    <p class="hint">"/", "n" và "?" chỉ chạy khi con trỏ không ở ô nhập.</p>`);
}

function shortcut(key) {
  if (key === "/") { $("[data-side-q]")?.focus(); return true; }
  if (key === "n") { act(pageNewTask); return true; }
  if (key === "?") { pageShortcuts(); return true; }
  return false;
}

// ---- the start chat: the office AI turns what people want into tickets -----------------------------------------

const CHAT = "chat";
// Pages a chat message may point to (tools/chat_tools.py UI_PAGES) → the attribute that opens them.
const CHAT_PAGES = { new_task: "data-new", repo: 'data-page="setup"', connections: 'data-page="connections"', rules: 'data-page="rules"', kb: 'data-page="kb"',
  standard: 'data-page="standard"', team: 'data-page="setup"', setup: 'data-page="setup"' };
const CHAT_STARTERS = [["new_task", "Giao việc bằng form", "pencil-square"], ["repo", "Thêm repo", "folder-plus"], ["connections", "Kết nối", "link"], ["rules", "Rules", "scale"],
  ["kb", "Kiến thức", "academic-cap"], ["standard", "Chuẩn tài liệu", "clipboard-document-check"]];
const chatAction = (page, label, ic = "") => `<button class="btn small" ${CHAT_PAGES[page] || 'data-page="setup"'}>${ic ? icon(ic) + " " : ""}${esc(label)}</button>`;

function chatShell() {
  return `<section class="pane focus chat" data-pane="${CHAT}">
    <div class="chat-head"><b>${icon("chat-bubble-left-right")} ${esc(state.chat.ai?.name || "Minions")}</b><span class="rev">Kể việc bạn cần: AI hỏi lại cho rõ rồi đề xuất ticket để bạn duyệt.</span></div>
    <div class="chat-log"><div id="welcome"></div><div data-chat-log></div><div class="cards" data-chat-cards></div></div>
    <div class="composer"><textarea data-chat-input placeholder="Ví dụ: Thêm hạn mức hoàn tiền theo loại khách cho repo pay-api… (Enter để gửi, Shift+Enter xuống dòng)"></textarea><button class="btn primary" data-chat-send>Gửi</button></div>
  </section>`;
}

async function loadChat() {
  const r = await api("/api/copilot");
  state.chat = { ...state.chat, conv: r.conversation, ai: r.ai, messages: r.messages, pending: r.pending, thinking: r.thinking };
  state.details[CHAT] = { detail: { pending: r.pending } };  // the cards' buttons look their item up here
}

function chatMessage(m) {
  if (m.author_kind === "user") {
    return `<div class="ev comment mine"><div class="bubble"><div class="when">Bạn · ${esc(fmtTime(m.created_at))}</div>${esc(m.body)}</div></div>`;
  }
  if (m.author_kind === "system") return systemLine(m, esc);
  const actions = (m.meta?.actions || []).map((a) => chatAction(a.page, a.label)).join("");
  return `<div class="chat-ai"><div class="when">${icon("sparkles")} ${esc(state.chat.ai?.name || "AI")} · ${esc(fmtTime(m.created_at))}</div>
    <div class="doc">${md(m.body)}</div>${actions ? `<div class="opts">${actions}</div>` : ""}</div>`;
}

const draftDoing = (c) => `${icon("sparkles")} ${esc(c.ai?.name || "AI")} ${c.tool ? `đang dùng ${esc(c.tool.replace(/^mcp__office__/, ""))}…` : "đang trả lời…"}`;

function draftHtml() {
  const c = state.chat;
  return `<span class="when" data-draft-when>${draftDoing(c)}</span> <button class="btn small" data-chat-stop title="Dừng câu trả lời; phần đã viết được giữ lại">${icon("stop")} Dừng</button>
    <div class="doc" data-draft-body>${c.draft ? md(c.draft) : ""}</div>`;
}

// Only the streamed answer changes on every piece: update its text, not the whole chat (the stop button stays put).
function renderDraft() {
  const pane = $(`.pane[data-pane="${CHAT}"]`);
  const block = pane && $("[data-chat-draft]", pane);
  if (!block) return renderChat();
  const box = $(".chat-log", pane);
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  $("[data-draft-when]", block).innerHTML = draftDoing(state.chat);
  $("[data-draft-body]", block).innerHTML = state.chat.draft ? md(state.chat.draft) : "";
  if (atEnd) box.scrollTop = box.scrollHeight;
}

function renderChat() {
  const pane = $(`.pane[data-pane="${CHAT}"]`);
  if (!pane) return;
  const log = $("[data-chat-log]", pane);
  const c = state.chat;
  const intro = `<div class="chat-ai"><div class="when">${icon("sparkles")} ${esc(c.ai?.name || "Minions")}</div><div class="doc">Chào bạn. Kể cho tôi việc cần làm (một tính năng, một lỗi, một tài liệu, một câu hỏi về hệ thống).
Tôi sẽ hỏi lại những điểm còn thiếu, rồi đề xuất ticket với quy trình phù hợp để bạn duyệt.</div>
    <div class="opts">${CHAT_STARTERS.map((starter) => chatAction(...starter)).join("")}</div></div>`;
  log.innerHTML = intro + (c.messages || []).map(chatMessage).join("") + (c.thinking ? `<div class="chat-ai thinking" data-chat-draft>${draftHtml()}</div>` : "");
  const cards = $("[data-chat-cards]", pane);
  const height = state.overCards === CHAT ? cards.getBoundingClientRect().height : 0;
  cards.innerHTML = paneCards(CHAT, c.pending).map((item) => cardHtml(item, CHAT)).join("");
  paintCards(cards);
  pinCards(cards, height);
  const box = $(".chat-log", pane);
  box.scrollTop = box.scrollHeight;
}

// ---- tabs ----------------------------------------------------------------------------------------------------

// The side panel's views: id (its tooltip, AO-103 BR-3), label, icon. Their switches sit on the panel itself, level with
// the ticket's head; a hidden panel leaves a rail of these icons on the right edge.
const SIDES = [["files", "Tệp", "folder"], ["changes", "Thay đổi", "code-bracket"], ["dossier", "Hồ sơ", "document-text"],
  ["sources", "Nguồn", "link"], ["rules", "Quy tắc", "scale"], ["access", "Truy cập", "key"]];

function renderTabs() {
  // the open tabs scroll inside their own strip, so the toggles at its right always stay in view (AO-7)
  $("#tabs").innerHTML = `
    <div class="tabs-scroll">${state.open.map((key) => {
      const t = ticketInfo(key);
      const label = isIde(key) ? ides.get(key)?.ide.title() || key.slice(IDE.length).replace(/^(project|ticket):/, "") : t ? t.title : key;
      // a ticket's key stays whole before its cut title, so tabs with alike titles still tell apart (AO-103 AC-9)
      const ticketKey = t && !isIde(key) ? `<span class="key">${esc(key)}</span>` : "";
      return `<button class="tab ${state.focus === key ? "on" : ""}" data-tab="${esc(key)}" title="${esc(ticketKey ? `${key} · ${label}` : label)}"><span class="dot ${esc(t?.status || "")}"></span>
        ${ticketKey}<span class="name">${isIde(key) ? icon("code-bracket") + " " : ""}${esc(label)}</span><span class="x" data-close="${esc(key)}">${icon("x-mark")}</span></button>`;
    }).join("")}</div>
    <div class="tabs-right">
      <button class="toggle ${state.split ? "on" : ""}" data-split title="Xem 2 việc cạnh nhau" aria-label="Xem 2 việc cạnh nhau">${icon("view-columns")}</button>
    </div>`;
}

// ---- panes ---------------------------------------------------------------------------------------------------

function paneKeys() {
  if (!state.focus) return [];
  if (!state.split) return [state.focus];
  const other = state.open.find((k) => k !== state.focus);
  return other ? [state.focus, other] : [state.focus];
}

function renderPanes() {
  const keys = paneKeys();
  const have = [...document.querySelectorAll("#panes > .pane")];
  if (keys.length && have.map((p) => p.dataset.pane).join("|") === keys.join("|")) {
    // same panes: keep the elements, so the field being typed in keeps its focus (renderPane restores it)
    for (const p of have) p.classList.toggle("focus", p.dataset.pane === state.focus);
  } else {
    if (keys.length) $("#panes").innerHTML = keys.map((k) => `<section class="pane ${k === state.focus ? "focus" : ""}" data-pane="${esc(k)}"></section>`).join("");
    else if (!$("#panes > .pane.chat")) $("#panes").innerHTML = chatShell();
  }
  if (!keys.length) { act(async () => { if (!state.chat.conv) await loadChat(); renderChat(); await renderWelcome(); }); renderSide(); return; }
  for (const key of keys) renderPane(key);
  renderSide();
}

function timeline(key) {
  const d = state.details[key];
  if (!d) return [];
  const runs = (d.detail.runs || []).slice(0, 4).reverse();
  const items = [];
  for (const run of runs) {
    const byCall = new Map();
    for (const a of state.acts[run.id] || []) {
      a.run = run.id;
      if (a.call_id && byCall.has(a.call_id)) items[byCall.get(a.call_id)] = a; // the call ended: replace "running"
      else { if (a.call_id) byCall.set(a.call_id, items.length); items.push(a); }
    }
  }
  // "Lịch sử": the ticket's comments (approvals, submissions, accepted differences, system notices, what people
  // wrote) in their place in time between the AI's activity.
  const notes = (d.detail.comments || []).map((c) => ({ kind: "comment", by: c.author_kind, author: c.author_id, title: c.body, at: c.created_at }));
  if (state.tl[key] === "history") return notes;
  const time = (x) => Date.parse(x.at || "") || 0;
  const merged = [];
  let n = 0;
  let last = 0;
  for (const a of items) {
    last = time(a) || last;
    while (n < notes.length && time(notes[n]) <= last) merged.push(notes[n++]);
    merged.push(a);
  }
  return [...merged, ...notes.slice(n)];
}

const COMMENT_ICON = icons({ system: "building-office", user: "chat-bubble-left-right", steer: "megaphone", change: "exclamation-triangle", actor: "sparkles", edit: "pencil-square" });
const MINE = new Set(["user", "steer", "edit"]);  // comments people wrote (the AI's are "actor", the office's "system")

function renderTimeline(items) {
  const out = [];
  let i = 0;
  while (i < items.length) {
    const a = items[i];
    if (a.kind === "read" || a.kind === "search") {
      let j = i;
      while (j < items.length && (items[j].kind === "read" || items[j].kind === "search")) j++;
      if (j - i >= 3) {
        out.push(`<div class="ev group" data-group><span class="ic">${ICON.read}</span><span class="tx">${icon("chevron-right", "fold")} Đã xem ${j - i} file / kết quả tìm</span></div>
          <div class="group-items">${items.slice(i, j).map(line).join("")}</div>`);
        i = j;
        continue;
      }
    }
    out.push(line(a));
    i++;
  }
  return out.join("");

  function line(a) {
    if (a.kind === "comment") {
      const who = a.by === "system" ? "" : a.author === "user" ? "Owner" : a.author || "";
      if (MINE.has(a.by)) {  // what people wrote: on their side, like a chat
        return `<div class="ev comment mine ${esc(a.by)}"><div class="bubble"><div class="when">${esc(who || "Bạn")} · ${esc(fmtTime(a.at))}${a.by === "steer" ? " · chỉ dẫn cho AI" : ""}</div>${esc(a.title)}</div></div>`;
      }
      return `<div class="ev comment ${esc(a.by)}"><span class="ic">${COMMENT_ICON[a.by] || COMMENT_ICON.user}</span><span class="tx"><span class="when">${esc(fmtTime(a.at))}${who ? ` · ${esc(who)}` : ""}</span> ${esc(a.title)}</span></div>`;
    }
    const cls = [a.kind, a.status === "running" ? "running" : "", a.status === "error" ? "error" : ""].join(" ");
    // a line opens on a click: the whole command, edit or text behind it, and what came back
    const id = a.run && a.seq ? `${a.run}:${a.call_id || a.seq}` : "";
    const view = id ? state.views[id] : null;
    if (view?.open && view.seq !== a.seq) loadView(id, a.run, a.seq);  // the call ended since: show its result too
    return `<div class="ev ${cls} ${id ? "viewable" : ""} ${view?.open ? "open" : ""}" ${id ? `data-view="${esc(id)}" data-run="${esc(a.run)}" data-seq="${a.seq}"` : ""}><span class="ic">${a.status === "running" ? icon("arrow-path") : ICON[a.kind] || icon("ellipsis-horizontal")}</span><span class="tx">${esc(lineText(a))}</span></div>${view?.open ? viewBlock(view) : ""}`;
  }
}

// The view under an activity line (a click on the line opens it): the full input of the tool call and its result.
function loadView(id, run, seq) {
  const view = (state.views[id] ||= { open: true });
  if (view.loading === seq) return;
  view.loading = seq;
  api(`/api/runs/${run}/events/${seq}/view`).then((data) => { Object.assign(view, { data, seq, error: "" }); }, (e) => { Object.assign(view, { seq, error: e.message }); })
    .finally(() => { view.loading = 0; renderPanes(); });
}

function viewBlock(view) {
  if (view.error) return `<div class="ev-view"><div class="v-note">${esc(view.error)}</div></div>`;
  const d = view.data;
  if (!d) return `<div class="ev-view"><div class="v-note">Đang tải…</div></div>`;
  const pre = (text, cls = "") => `<pre class="${cls}">${esc(text)}</pre>`;
  if (d.kind !== "call") {
    const p = d.payload || {};
    const text = p.text ?? p.summary ?? JSON.stringify(p, null, 2);
    return `<div class="ev-view">${pre(String(text))}</div>`;
  }
  const inp = d.input || {};
  const parts = [`<div class="v-head">${esc(d.tool || "")}${inp.description ? " · " + esc(inp.description) : ""}</div>`];
  if (typeof inp.command === "string") parts.push(pre("$ " + inp.command, "cmd"));
  else if (inp.old_string !== undefined || inp.new_string !== undefined) {
    const lines = (text, sign) => String(text || "").split("\n").map((l) => `<span class="${sign === "-" ? "del" : "add"}">${esc(sign + " " + l)}</span>`).join("");
    parts.push(`<div class="v-note">${esc(inp.file_path || "")}</div><pre class="diff">${lines(inp.old_string, "-")}${lines(inp.new_string, "+")}</pre>`);
  } else if (typeof inp.content === "string" && inp.file_path) parts.push(`<div class="v-note">${esc(inp.file_path)}</div>` + pre(inp.content));
  else parts.push(pre(JSON.stringify(inp, null, 2)));
  if (d.done) parts.push(`<div class="v-head">${d.error ? "Lỗi" : "Kết quả"}</div>` + pre(d.result || "(không có nội dung)", d.error ? "err" : ""));
  else parts.push(`<div class="v-note">Đang chạy, chưa có kết quả…</div>`);
  return `<div class="ev-view">${parts.join("")}</div>`;
}

// While a run is going, the last line of the activity always says what is happening now and for how long: the
// tool or office check that is running, or the AI thinking since its last step. The seconds tick on the page
// (tickNow), so a long test run or a quiet model never looks like a frozen ticket (AO-19). A tool without a result
// for over 60 s says so ("đang chờ Grep · 61s"), in the warning colour after 180 s (AO-16).
function nowLine(key) {
  const run = (state.details[key]?.detail.runs || [])[0];
  if (!run || run.status !== "running") return "";
  const acts = timeline(key).filter((a) => a.kind !== "comment");
  const busy = [...acts].reverse().find((a) => a.status === "running");
  const last = acts[acts.length - 1];
  const wait = waitingOf(acts);
  const line = {
    what: busy ? busy.title : last ? "AI đang nghĩ / chuẩn bị bước tiếp theo" : "Đang khởi động AI",
    since: busy?.at || last?.at || run.started_at || "", busy: Boolean(busy), waitTool: wait?.tool || "", waitSince: wait?.since || "",
  };
  const shown = nowText(line);
  return `<div class="ev now ${busy ? "busy" : "quiet"}${shown.warn ? " warn" : ""}" data-now="${esc(JSON.stringify(line))}">
    <span class="ic spin">${icon("arrow-path")}</span><span class="tx">${esc(shown.text)}</span></div>`;
}

// The wait of a running ticket's turn for its header chip (AO-16 AC-1): from its timeline, like the last line.
function paneWait(key) {
  const run = (state.details[key]?.detail.runs || [])[0];
  return run?.status === "running" ? waitingOf(timeline(key).filter((a) => a.kind !== "comment")) : null;
}

// The chip after the status in the header: "đang chờ Grep · 61s" once the turn waits over 60 s (tickNow shows it).
function waitChip(wait) {
  if (!wait) return "";
  const shown = waitView(wait.tool, wait.since);
  return `<span class="chip wait${shown.level === "warn" ? " warn" : ""}" data-wait-chip data-wait-tool="${esc(wait.tool)}" data-wait-since="${esc(wait.since)}" ${shown.text ? "" : "hidden"}>${esc(shown.text)}</span>`;
}

function tickNow() {
  for (const el of document.querySelectorAll("[data-now]")) {
    const shown = nowText(JSON.parse(el.dataset.now));
    el.classList.toggle("warn", shown.warn);
    el.querySelector(".tx").textContent = shown.text;
  }
  // the header chip and the sidebar dot of a ticket whose turn waits for a tool
  for (const el of document.querySelectorAll("[data-wait-tool]")) {
    const wait = waitView(el.dataset.waitTool, el.dataset.waitSince);
    el.classList.toggle("warn", wait.level === "warn");
    if (el.hasAttribute("data-wait-chip")) { el.hidden = !wait.text; el.textContent = wait.text; }
  }
}

// The latest run failed: what kind of failure and whether a person must act (SI-38). runs[0] is the newest.
const FAILURE_LABEL = { network: "mạng/API", runtime_start: "lỗi khởi động", command_timeout: "lệnh quá giờ", auth: "chưa đăng nhập", ai: "lỗi của AI" };
function runError(runs) {
  const run = (runs || [])[0];
  if (!run || run.status !== "failed" || !run.error_kind) return "";
  const passing = ["network", "runtime_start"].includes(run.error_kind);
  return `<div class="run-error ${passing ? "passing" : ""}" data-run-error="${esc(run.error_kind)}"><span class="chip">${esc(FAILURE_LABEL[run.error_kind] || run.error_kind)}</span><span class="tx">${esc(run.error || "")}</span></div>`;
}

// Medium/high review findings with the AI's reply (gate card payload `review`, /stage `review`).
function reviewList(items) {
  if (!(items || []).length) return "";
  const rows = items.map((r) => `<li><b>${esc(r.id)}</b> <span class="sev ${esc(r.severity)}">${esc(r.severity)}</span> <code>${esc(r.where)}</code> ${esc(r.claim)}
    <div class="reply">→ ${esc(r.reply)}${r.label ? ` <span class="chip warn">${esc(r.label)}</span>` : ""}${r.reviewer_note ? ` · reviewer: ${esc(r.reviewer_note)}` : ""}</div></li>`).join("");
  return `<div class="review"><div class="who">Điểm review</div><ul>${rows}</ul></div>`;
}

// Checks of the current stage run that need a person: a failed one can be waived ("Miễn", with a reason; never
// no_secrets), a waived one says by whom and why. Waivers saved before the checks ran show too.
const UNWAIVABLE = ["no_secrets"];
function checkList(d, t) {
  const run = (d.stage?.stage_runs || []).filter((r) => r.stage === t.stage).pop();
  if (!run) return "";
  const waived = new Map((run.waivers || []).map((w) => [w.check, w]));
  const failed = run.finished_at ? [] : (run.checks || []).filter((c) => c.status === "failed" && !waived.has(c.id));
  if (!failed.length && !waived.size) return "";
  const form = state.bypass[t.key];
  const rows = failed.map((c) => `<li class="check-failed">${icon("x-circle", "bad")} <b>${esc(c.id)}</b> ${esc(c.summary)}
      ${UNWAIVABLE.includes(c.id) ? `<span class="chip">không miễn được</span>` : form?.waive === c.id ? waiveForm(c.id, form.text) : `<button class="btn small" data-waive="${esc(c.id)}" title="Coi check này là đã qua trong lượt này (cần lý do)">Miễn</button>`}</li>`)
    .concat([...waived.values()].map((w) => `<li class="check-waived">${icon("exclamation-triangle", "warn")} <b>${esc(w.check)}</b> <span class="chip warn">đã miễn</span>
      <div class="reply">bởi ${esc(w.by_name)} · ${esc(String(w.at || "").slice(0, 16).replace("T", " "))} · ${esc(w.reason)}</div></li>`));
  const round = roundText(run.rounds);
  return `<div class="review checks"><div class="who">Kiểm tra (lần ${esc(run.attempt)}${round ? ` · ${esc(round)}` : ""})</div><ul>${rows.join("")}</ul></div>`;
}

// CI of the pull request's head commit at stage pr (AO-26): status, red checks, rounds the AI used of 2.
function ciPanel(ci) {
  if (!ci) return "";
  const v = ciView(ci);
  const failed = v.failed.map((name) => `<code>${esc(name)}</code>`).join(" ");
  return `<div class="doc-panel ci" data-ci><b>CI</b> <span class="chip ${esc(v.cls)}" data-ci-status>${esc(v.label)}</span> ${failed}
    <span class="rev" title="Số commit CI đỏ AI đã được giao sửa trong lượt này của giai đoạn / tối đa">vòng sửa ${esc(v.rounds)}</span>${v.note ? ` <span class="chip warn">${esc(v.note)}</span>` : ""}</div>`;
}

// Failed stage_complete rounds of a stage run against its limit (AO-23): "vòng 2/3"; the latest round holds the limit
// in force, 0 = no limit.
function roundText(rounds) {
  if (!rounds?.length) return "";
  const limit = rounds[rounds.length - 1].limit;
  return limit ? `vòng ${rounds.length}/${limit}` : `vòng ${rounds.length}, không giới hạn`;
}

// Inline forms of "Miễn" and "Ép trạng thái": the reason is typed on the page; the send button stays disabled while
// it is blank (bypassInput enables it without a re-render, so the caret stays where it is).
function waiveForm(check, text) {
  return `<div class="bypass-form" data-bypass-form>
    <textarea data-bypass-text rows="2" placeholder="Lý do miễn ${esc(check)} (bắt buộc; chỉ có hiệu lực trong lượt này của giai đoạn)…">${esc(text)}</textarea>
    <div class="opts"><button class="btn small good" data-waive-send="${esc(check)}" data-bypass-send ${text.trim() ? "" : "disabled"}>Miễn</button>
      <button class="btn small" data-bypass-cancel>Huỷ</button></div></div>`;
}

const TICKET_STATUSES = [["backlog", "Backlog"], ["todo", "Cần làm"], ["in_progress", "Đang làm"], ["in_review", "Chờ duyệt"], ["blocked", "Bị chặn"], ["done", "Xong"], ["cancelled", "Huỷ"]];

function forceForm(t) {
  const form = state.bypass[t.key];
  if (!form?.force) return "";
  const choices = TICKET_STATUSES.map(([v, l]) => `<option value="${v}" ${v === form.status ? "selected" : ""}>${esc(l)} (${v})</option>`).join("");
  return `<div class="review bypass-form" data-bypass-form><div class="who">Ép trạng thái (đang là ${esc(t.status)}; bỏ qua quy tắc chuyển, AI đang chạy sẽ bị dừng)</div>
    <label>Trạng thái mới <select data-bypass-status>${choices}</select></label>
    ${form.status === "done" && t.stage ? `<div class="proposal-warn">${icon("exclamation-triangle")} Ép xong: các giai đoạn còn lại bị bỏ qua (skipped) và ticket đóng hẳn.</div>` : ""}
    <textarea data-bypass-text rows="2" placeholder="Lý do ép trạng thái (bắt buộc)…">${esc(form.text)}</textarea>
    <div class="opts"><button class="btn small primary" data-force-send data-bypass-send ${form.text.trim() ? "" : "disabled"}>Ép</button>
      <button class="btn small" data-bypass-cancel>Huỷ</button></div></div>`;
}

// Typing in an inline bypass form: keep the text, enable the send button when there is a reason; a new status
// re-renders the pane (the warning for done).
function bypassInput(e) {
  const el = e.target;
  const key = el.closest?.("[data-pane]")?.dataset.pane;
  const form = key && state.bypass[key];
  if (!form) return;
  if (el.hasAttribute("data-bypass-text")) {
    form.text = el.value;
    const send = el.closest("[data-bypass-form]")?.querySelector("[data-bypass-send]");
    if (send) send.disabled = !el.value.trim();
  } else if (el.hasAttribute("data-bypass-status") && form.status !== el.value) {
    form.status = el.value;
    renderPane(key);
  }
}

// Acceptance criteria tagged [review]: how to check them (requirements) and how the AI did (handoff).
function reviewAcList(items) {
  if (!(items || []).length) return "";
  const rows = items.map((a) => `<li><b>${esc(a.id)}</b> ${esc(a.title)}
    <div class="reply">Cách kiểm: ${esc(a.how || "—")}</div><div class="reply">Đã kiểm: ${esc(a.done)}</div></li>`).join("");
  return `<div class="review"><div class="who">AC kiểm bằng review</div><ul>${rows}</ul></div>`;
}

const shotUrl = (key, id) => `/api/tickets/${encodeURIComponent(key)}/artifacts/${encodeURIComponent(id)}/file`;

// Acceptance criteria tagged [ui]: the AI's screenshots (click for the large image), or why none could be taken.
function uiEvidenceList(items, key) {
  if (!(items || []).length) return "";
  const rows = items.map((a) => {
    const shots = (a.shots || []).map((s) => {
      const label = s.caption || s.name;
      return `<button class="shot" data-shot="${esc(shotUrl(key, s.id))}" data-shot-title="${esc(`${a.id} · ${label}`)}" title="${esc(label)}"><img src="${esc(shotUrl(key, s.id))}" alt="${esc(label)}" loading="lazy"></button>`;
    }).join("");
    const missing = (a.reasons || []).length
      ? `<div class="reply"><span class="chip warn">${icon("exclamation-triangle")} không chụp được</span> ${esc(a.reasons.join("; "))}</div>`
      : `<div class="reply"><span class="chip warn">chưa có ảnh</span></div>`;
    return `<li><b>${esc(a.id)}</b> ${esc(a.title)}${shots ? `<div class="shots">${shots}</div>` : missing}</li>`;
  }).join("");
  return `<div class="review"><div class="who">Bằng chứng giao diện</div><ul>${rows}</ul></div>`;
}

// ---- Doc Core on a gate card: what the approver needs so that nobody traces by hand -------------------------------

const DOC_STATE = { khop: "good", lech: "warn", cu: "warn", loi: "bad", chua_kiem: "" };
const docChip = (d) => `<span class="chip ${DOC_STATE[d.state] || ""}" title="${esc(d.key)}">${esc(d.key)}: ${esc(d.label)}</span>`;
const findingWhere = (f) => `${esc(f.rule)} · ${esc(f.item || f.doc)}`;

// What a person entered on a card: kept here, so a re-render (any live event) changes nothing they chose. Dropped when
// the card is answered or gone (loadTicket).
function cardDraft(id, key) {
  return state.cardDrafts[id] ||= { ticket: key, note: "", accept: {}, tasks: {}, comments: {}, cm: {}, open: {}, error: "" };
}

const pendingItem = (key, id) => (state.details[key]?.detail.pending || []).find((x) => x.id === id);

// A small comment button on a row: one line of feedback on that very item, sent with "Trả lại" (or kept with "Duyệt").
function rowRemark(draft, doc, item, locked) {
  if (locked) return { btn: "", box: "" };
  const k = `${doc}|${item}`;
  const on = draft.cm[k] || draft.comments[k];
  return {
    btn: `<button class="cm ${on ? "on" : ""}" data-cm="${esc(k)}" title="Góp ý riêng cho ${esc(item)}" aria-label="Góp ý riêng cho ${esc(item)}">${icon("chat-bubble-left-right")}</button>`,
    box: on ? `<input type="text" class="cm-box" data-d="comment" data-di="${esc(k)}" value="${esc(draft.comments[k] || "")}" placeholder="Góp ý cho ${esc(item)}…" aria-label="Góp ý cho ${esc(item)}">` : "",
  };
}

// opts.locked: the person looking already approved — nothing to type.
function docCoreBlock(p, draft, opts) {
  const v = p.doc_core;
  if (!v) return "";
  const fixed = opts.locked;
  const states = Object.entries(v.states || {}).map(([key, s]) => docChip({ key, ...s })).join(" ");
  const open = (v.open || []).map((f) => {
    const r = rowRemark(draft, f.doc, f.item || f.rule, fixed);
    return `<li class="finding open"><b>${findingWhere(f)}</b> ${esc(f.message)} ${r.btn}
      ${fixed ? "" : `<input type="text" data-d="accept" data-di="${esc(f.id)}" value="${esc(draft.accept[f.id] || "")}" placeholder="Lý do chấp nhận (để trống = chưa chấp nhận)" aria-label="Lý do chấp nhận ${esc(f.rule)}">`}${r.box}</li>`;
  }).join("");
  const accepted = (v.accepted || []).map((f) => `<li class="finding"><b>${findingWhere(f)}</b> ${esc(f.message)}<div class="reply">${icon("check-circle")} đã chấp nhận: ${esc(f.reason || "")}</div></li>`).join("");
  const warnings = (v.warnings || []).map((f) => `<li class="finding"><b>${findingWhere(f)}</b> ${esc(f.message)}</li>`).join("");
  const trace = (v.trace || []).map((t) => {
    const isTask = p.spawn && (v.tasks || []).some((x) => x.id === t.id); // its comment button is on the task row below
    const r = rowRemark(draft, t.doc, t.id, fixed || isTask);
    return `<tr><td><code>${esc(t.doc)}</code></td><td><b>${esc(t.id)}</b> ${esc(t.title || "")}${r.box}</td><td>${esc((t.traces || []).join(", "))}</td><td>${r.btn}</td></tr>`;
  }).join("");
  const changes = (v.declared_changes || []).map((c) => {
    const r = rowRemark(draft, c.doc, c.id, fixed);
    return `<li><code>${esc(c.doc)}</code> <b>${esc(c.id)}</b> ${esc(c.title || "")} — đổi so với <b>${esc(c.changes)}</b> ${r.btn}${c.old ? `<pre>${esc(c.old)}</pre>` : ""}${r.box}</li>`;
  }).join("");
  const assumptions = (v.assumptions || []).map((a) => {
    const r = rowRemark(draft, a.doc, a.id, fixed);
    return `<li><code>${esc(a.doc)}</code> <b>${esc(a.id)}</b> ${esc(a.text)} ${r.btn}${r.box}</li>`;
  }).join("");
  const baseline = Object.entries(v.baseline || {}).map(([doc, from]) => `<li><code>${esc(doc)}</code> viết theo ${esc(Object.entries(from).map(([k, r]) => `${k} bản ${r}`).join(", ") || "—")}</li>`).join("");
  const part = (name, title, body, open_) => body ? `<details class="doc-part" data-part="${name}"${draft.open[name] ?? open_ ? " open" : ""}><summary>${title}</summary>${body}</details>` : "";
  const n = (v.open || []).length;
  const unchecked = v.crosscheck && v.crosscheck.ran === false;
  return `<div class="doc-core" data-doccore>
    ${states ? `<div class="doc-states">${states}</div>` : ""}
    ${unchecked ? `<div class="proposal-warn">${icon("exclamation-triangle")} CHƯA đối chiếu được bằng AI${v.crosscheck.reason ? `: ${esc(v.crosscheck.reason)}` : ""}. Chưa ai so nghĩa các tài liệu với nhau: hãy đọc kỹ hơn.</div>` : ""}
    ${part("open", `${icon("exclamation-triangle", "warn")} Điểm lệch chưa xử lý (${n}): sửa, hoặc chấp nhận kèm lý do`, open ? `<ul>${open}</ul>` : "", true)}
    ${part("warnings", `Cảnh báo (${(v.warnings || []).length})`, warnings ? `<ul>${warnings}</ul>` : "")}
    ${part("accepted", `Đã chấp nhận (${(v.accepted || []).length})`, accepted ? `<ul>${accepted}</ul>` : "")}
    ${part("changes", `Thay đổi so với hiện trạng (${(v.declared_changes || []).length})`, changes ? `<ul>${changes}</ul>` : "", true)}
    ${part("assumptions", `Giả định cần xác nhận (${(v.assumptions || []).length})`, assumptions ? `<ul>${assumptions}</ul>` : "", true)}
    ${part("trace", `Truy vết (${(v.trace || []).length})`, trace ? `<table class="trace"><tr><th>Tài liệu</th><th>Mục</th><th>Truy vết tới</th><th></th></tr>${trace}</table>` : "")}
    ${part("baseline", "Viết dựa trên", baseline ? `<ul>${baseline}</ul>` : "")}
    ${spawnBlock(p, draft, opts)}</div>`;
}

const taskChoice = (p, draft, id) => ({ keep: true, flow: (p.spawn?.flows || [])[0] || "", ...draft.tasks[id] });

// A breakdown: one row per task. The approver keeps or drops it and picks its flow.
function spawnBlock(p, draft, opts) {
  const sp = p.spawn;
  const tasks = p.doc_core?.tasks || [];
  if (!sp || !tasks.length) return "";
  const off = opts.locked ? " disabled" : "";
  const flowName = (f) => ({ task: "Thiết kế rồi code", "task-spec": "Chỉ thiết kế" })[f] || f;
  const rows = tasks.map((t) => {
    const c = taskChoice(p, draft, t.id);
    const r = rowRemark(draft, "breakdown", t.id, opts.locked);
    return `<div class="spawn-row ${c.keep ? "" : "off"}" data-task="${esc(t.id)}">
      <label><input type="checkbox" data-d="task" data-di="${esc(t.id)}:keep" ${c.keep ? "checked" : ""}${off} aria-label="Tạo ${esc(t.id)}"> <b>${esc(t.id)}</b> ${esc(t.title)}</label>${t.has_spec ? "" : ` <span class="chip bad">thiếu spec</span>`}
      <select data-d="task" data-di="${esc(t.id)}:flow"${off} aria-label="Luồng của ${esc(t.id)}">${(sp.flows || []).map((f) => `<option value="${esc(f)}" ${f === c.flow ? "selected" : ""}>${esc(flowName(f))}</option>`).join("")}</select>
      ${r.btn}${r.box}</div>`;
  }).join("");
  return `<details class="doc-part" data-part="tasks"${draft.open.tasks ?? true ? " open" : ""}><summary>Task sẽ tạo khi duyệt (${tasks.length})</summary>${rows}</details>`;
}

// What the approver chose on a Doc Core card: findings accepted with a reason, tasks dropped, their flows.
function gateAnswer(p, draft) {
  const out = {};
  const open = new Set((p.doc_core?.open || []).map((f) => f.id));
  const accept = Object.fromEntries(Object.entries(draft.accept).filter(([id, why]) => open.has(id) && why.trim()).map(([id, why]) => [id, why.trim()]));
  if (Object.keys(accept).length) out.accept = accept;
  const tasks = p.spawn ? p.doc_core?.tasks || [] : [];
  if (tasks.length) {
    const pick = tasks.map((t) => [t.id, taskChoice(p, draft, t.id)]);
    out.drop = pick.filter(([, c]) => !c.keep).map(([id]) => id);
    out.flows = Object.fromEntries(pick.map(([id, c]) => [id, c.flow]));
  }
  return out;
}

const gateRemarks = (draft) => Object.entries(draft.comments).filter(([, text]) => text.trim()).map(([k, text]) => ({ doc: k.split("|")[0], item: k.split("|")[1], text: text.trim() }));

// Why approving is not possible yet ("" = it is): every open difference needs a reason, or a fix.
function gateBlock(p, draft) {
  if (!p.doc_core) return "";
  const left = (p.doc_core.open || []).filter((f) => !(draft.accept[f.id] || "").trim()).length;
  return left ? `Còn ${left} điểm lệch chưa có lý do: ghi lý do chấp nhận cho từng điểm, hoặc trả lại để sửa.` : "";
}

// The approve button and the line next to it follow what is typed, without re-rendering the card.
function syncCard(c, key) {
  const item = pendingItem(key, c.dataset.card);
  const btn = c.querySelector('[data-approve="1"]');
  if (!item || item.kind !== "approve_stage" || !btn || btn.dataset.locked) return;
  const why = gateBlock(item.payload || {}, cardDraft(item.id, key));
  btn.disabled = !!why;
  btn.title = why;
  const line = c.querySelector("[data-why]");
  if (line) line.textContent = why;
}

// A stage gate: anyone approves it (the requester too) or sends it back; one approval passes it.
function gateCard(item, key) {
  const p = item.payload || {};
  const d = state.details[key] || {};
  const draft = cardDraft(item.id, key);
  const knowledge = p.gate === "knowledge";
  const rights = d.stage?.cards?.[item.id];
  const mine = rights?.approved || (p.approvals || []).some((a) => a.by === state.me);
  const locked = mine;
  const checks = (p.checks || []).map((c) => `<li>${c.status === "passed" ? icon("check-circle", "good") : c.status === "failed" ? icon("x-circle", "bad") : icon("forward")} ${esc(c.id)}: ${esc(c.summary)}</li>`).join("");
  const kb = (p.kb || []).map((k) => `<li>${esc(k)}</li>`).join("");
  const head = `${icon("hand-raised")} ${esc(p.stage_title)} xong — cần duyệt (ai cũng duyệt được)`;
  const back = p.last_rejection;
  const backNote = back ? `<div class="card-back">${icon("arrow-uturn-left")} ${back.by === state.me ? "Bạn" : esc(back.by_name || back.by || "Người duyệt")} đã trả lại${back.at ? ` (${esc(fmtTime(back.at))})` : ""}: ${esc(back.note || "(không ghi chú)")}
      ${(back.comments || []).length ? `<ul>${back.comments.map((c) => `<li><code>${esc(c.doc)}</code> <b>${esc(c.item)}</b> ${esc(c.text)}</li>`).join("")}</ul>` : ""}</div>` : "";
  const stored = Object.fromEntries((d.detail?.documents || []).map((x) => [x.key, x]));
  const docs = (p.docs || []).map((x) => {
    const was = back?.revision_by_doc?.[x.key];
    const ok = stored[x.key]?.approved_revision;
    const diff = was && was < x.revision ? `<button class="link" data-doc-diff="${esc(x.key)}" data-from="${esc(was)}">thay đổi so với bản đã trả lại</button>`
      : ok && ok < x.revision ? `<button class="link" data-doc-diff="${esc(x.key)}" data-from="${esc(ok)}">thay đổi so với bản đã duyệt</button>` : "";
    return `<button class="btn small" data-doc-open="${esc(x.key)}" title="Mở tài liệu để đọc">${icon("document-text")} ${esc(x.key)} bản ${esc(x.revision)}</button>${diff ? ` (${diff})` : ""}`;
  }).join(" ");
  const why = locked ? "" : gateBlock(p, draft);
  const lockNote = mine ? "Bạn đã duyệt thẻ này." : "";
  const yes = `${icon("hand-thumb-up")} ${knowledge ? "Xác nhận" : "Duyệt"}`;
  const no = `${icon("hand-thumb-down")} ${knowledge ? "Bỏ (theo ghi chú)" : "Trả lại"}`;
  const hint = knowledge ? "Bỏ mục sai: 'bỏ 2, 5'" : "Ghi chú khi trả lại, hoặc câu hỏi (bấm Hỏi)…";
  return `<div class="card gate ${locked ? "locked" : ""}" data-card="${esc(item.id)}"><div class="who">${head}</div>
    ${backNote}
    <div class="q">${esc(p.summary)}</div>
    ${docs ? `<div class="gate-docs"><span class="who">Duyệt:</span> ${docs}</div>` : ""}
    ${checks ? `<ul>${checks}</ul>` : ""}${docCoreBlock(p, draft, { locked })}${reviewList(p.review)}${reviewAcList(p.review_acs)}${uiEvidenceList(p.ui_evidence, p.ticket)}${kb ? `<div class="who">Kiến thức AI ghi lại:</div><ul>${kb}</ul>` : ""}
    ${(p.access || []).length ? `<div class="who">Duyệt kèm quyền: ${esc(p.access.join(", "))}</div>` : ""}
    <div class="gate-foot">
      ${draft.error ? `<div class="card-error" role="alert">${icon("exclamation-triangle")} ${esc(draft.error)}</div>` : ""}
      ${lockNote ? `<div class="card-lock">${esc(lockNote)}</div>` : ""}
      <div class="composer inline"><textarea placeholder="${esc(hint)}" data-text data-d="note">${esc(draft.note)}</textarea></div>
      <div class="opts">${mine ? "" : `<button class="btn good" data-approve="1" ${why ? `disabled title="${esc(why)}"` : ""}>${yes}</button>
        <button class="btn bad" data-approve="0">${no}</button>`}
        <button class="btn" data-ask title="Ghi nội dung ô trên lên ticket như một câu hỏi hay góp ý cho AI và người viết; thẻ vẫn mở, không bị trả lại">${icon("question-mark-circle")} Hỏi</button>
        <span class="why" data-why>${esc(why)}</span></div>
    </div></div>`;
}

// The documents of a ticket in a pack flow: state of each, parent epic, child tasks.
function docPanel(d, t) {
  const v = d.stage?.docs;
  if (!v) return "";
  const docs = (v.docs || []).map((x) => `${docChip(x)}<span class="rev">bản ${esc(x.revision)}${x.approved_revision ? ` · duyệt bản ${esc(x.approved_revision)}` : " · chưa duyệt"}</span>`).join(" ");
  const kids = (v.children || []).map((c) => `<li><button class="link" data-open-ticket="${esc(c.key)}">${esc(c.key)}</button> ${esc(c.title)}
      <span class="chip ${esc(c.status)}">${esc(c.stage || c.status)}</span> ${(c.docs || []).map(docChip).join(" ")}</li>`).join("");
  const open = (v.open || []).length;
  return `<div class="doc-panel">
    <div class="doc-panel-head"><b>Tài liệu</b> ${docs || `<span class="rev">chưa có</span>`}
      ${open ? `<span class="chip bad">${open} điểm chưa đạt</span>` : ""}
      ${v.parent ? `<span class="rev">thuộc epic <button class="link" data-open-ticket="${esc(v.parent.key)}">${esc(v.parent.key)}</button> ${esc(v.parent.title)}</span>` : ""}
      ${v.is_epic && !["done", "cancelled"].includes(t.status) ? `<button class="btn small" data-grow title="Thêm yêu cầu hoặc tài liệu vào epic: AI phân tích phần mới, task đã có giữ nguyên">${icon("plus")} Bổ sung epic</button>` : ""}
      ${(v.switch_to || []).map((s) => `<button class="btn small" data-flow="${esc(s.template)}" title="Đổi quy trình, giữ nguyên chỗ đang làm">${icon("arrows-right-left")} ${esc(s.title)}</button>`).join("")}
      ${v.is_epic ? `<button class="btn small" data-std="ticket:${esc(t.key)}" title="Chuẩn tài liệu riêng cho epic này và các task của nó">${icon("cog-6-tooth")} Chuẩn</button>` : ""}</div>
    ${kids ? `<ul class="doc-kids">${kids}</ul>` : ""}</div>`;
}

// Links of a ticket to other tickets: from its documents ("Phụ thuộc: AO-14") or added here.
function linkPanel(d, t) {
  const links = d.detail.links || [];
  if (!links.length && !d.stage?.docs) return "";
  const rows = links.map((l) => `<span class="link-chip ${esc(l.status)}" title="${esc(l.detail ? "ghi ở " + l.detail : l.origin === "manual" ? "thêm tay" : "")}">
      ${esc(l.label)}: <button class="link" data-open-ticket="${esc(l.ticket)}">${esc(l.ticket)}${l.item ? "/" + esc(l.item) : ""}</button> ${esc(l.title)}
      <span class="rev">${esc(l.stage || l.status)}</span>${l.origin === "manual" && l.outgoing ? `<button class="x" data-link-rm="${esc(l.relation)}|${esc(l.ticket)}" title="Bỏ liên kết" aria-label="Bỏ liên kết">${icon("x-mark")}</button>` : ""}</span>`).join("");
  return `<div class="doc-panel links"><b>Liên kết</b> ${rows || `<span class="rev">chưa có</span>`}
    ${["done", "cancelled"].includes(t.status) ? "" : `<button class="btn small" data-link-add title="Ticket này phụ thuộc / liên quan / thay thế ticket nào">${icon("plus")} Liên kết</button>`}</div>`;
}

const LINK_WORDS = { "phụ thuộc": "depends_on", "phu thuoc": "depends_on", "liên quan": "relates", "lien quan": "relates", "thay thế": "supersedes", "thay the": "supersedes" };

function card(item, key) {
  const p = item.payload || {};
  if (item.kind === "question") {
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${esc(p.asked_by || "AI")} hỏi</div>
      <div class="q">${esc(p.question)}</div>${p.context ? `<div class="who">${esc(p.context)}</div>` : ""}
      <div class="opts">${(p.options || []).map((o) => `<button class="btn ${o === p.recommended ? "rec" : ""}" data-answer="${esc(o)}">${o === p.recommended ? icon("star") + " " : ""}${esc(o)}</button>`).join("")}</div>
      <div class="composer inline"><textarea placeholder="Hoặc trả lời bằng chữ… (Enter để gửi)" data-text data-d="note">${esc(cardDraft(item.id, key).note)}</textarea><button class="btn" data-answer-text>Trả lời</button></div></div>`;
  }
  if (item.kind === "approve_stage") return gateCard(item, key);
  if (item.kind === "propose_tickets") return proposalCard(item);
  if (item.kind === "review_learned") return learnedCard(item);
  if (item.kind === "env_access") {
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("key")} AI xin quyền ${esc(p.level_label)} vào ${esc(p.resource)} (${esc(p.env)}) trong ${esc(p.ttl_h)}h — cần duyệt (ai cũng duyệt được)</div>
      <div class="q">${esc(p.reason)}</div><div class="opts"><button class="btn good" data-approve="1">Cho phép</button><button class="btn bad" data-approve="0">Không</button></div></div>`;
  }
  if (item.kind === "waive_check") {
    const failed = (p.failed || []).map((c) => `<li>${icon("x-circle", "bad")} ${esc(c.id)}: ${esc(c.summary)}</li>`).join("");
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("exclamation-triangle", "warn")} AI xin miễn check <b>${esc(p.check)}</b> (${esc(p.stage_title)}) — ai cũng duyệt được</div>
      <div class="q">${esc(p.reason)}</div>${failed ? `<ul>${failed}</ul>` : ""}
      <div class="composer inline"><textarea placeholder="Ghi chú khi đồng ý / không đồng ý…" data-text data-d="note">${esc(cardDraft(item.id, key).note)}</textarea></div>
      <div class="opts"><button class="btn good" data-approve="1">Đồng ý miễn</button><button class="btn bad" data-approve="0">Không, sửa đi</button></div></div>`;
  }
  if (item.kind === "round_limit") {
    const rounds = (p.rounds || []).map((r) => `<li>Vòng ${esc(r.n)}/${esc(r.limit)}: ${icon("x-circle", "bad")} ${esc((r.failed || []).join(", "))}
      ${r.summary ? `<div class="reply">AI ghi: ${esc(r.summary)}</div>` : ""}</li>`).join("");
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("no-symbol", "bad")} AI đã sửa check hết ${esc(p.limit)} vòng ở ${esc(p.stage_title)} mà vẫn fail — ai cũng trả lời được</div>
      <ul>${rounds}</ul>
      <div class="composer inline"><textarea placeholder="Ghi chú cho AI khi cho thêm vòng (không bắt buộc)…" data-text data-d="note">${esc(cardDraft(item.id, key).note)}</textarea></div>
      <div class="opts"><button class="btn good" data-approve="1" title="Số vòng về 0, AI chạy tiếp và đọc ghi chú">Cho thêm vòng</button>
        <button class="btn bad" data-approve="0" title="Đóng thẻ, ticket ở lại chờ người, AI không chạy lại">Tôi tự xử lý</button></div></div>`;
  }
  if (item.kind === "ci_red") {
    const failed = (p.failed || []).map((c) => `<li>${icon("x-circle", "bad")} ${esc(c.name)}${c.description ? `: ${esc(c.description)}` : ""}${ciLink(c.url) ? ` <a href="${esc(ciLink(c.url))}" target="_blank" rel="noreferrer noopener">link</a>` : ""}</li>`).join("");
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("no-symbol", "bad")} CI của PR vẫn đỏ trên commit <code>${esc(String(p.commit || "").slice(0, 10))}</code> sau ${esc(p.limit)} vòng AI sửa — ai cũng trả lời được</div>
      <ul>${failed}</ul>
      <div class="composer inline"><textarea placeholder="Ghi chú cho AI khi cho thêm vòng (không bắt buộc)…" data-text></textarea></div>
      <div class="opts"><button class="btn good" data-approve="1" title="AI được đánh thức 1 lần với lỗi CI của commit này">Cho AI thêm 1 vòng</button>
        <button class="btn bad" data-approve="0" title="CI đỏ không đánh thức AI nữa trong lượt này của giai đoạn PR">Người tự xử lý</button></div></div>`;
  }
  if (item.kind === "external_timeout") {
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("no-symbol", "bad")} Công cụ ngoài chưa cho kết quả check <b>${esc(p.check)}</b> (${esc(p.stage_title)}) — ai cũng trả lời được, AI không được đánh thức</div>
      <div class="q">${esc(p.reason)}</div>
      <div class="composer inline"><textarea placeholder="Ghi chú (không bắt buộc)…" data-text data-d="note">${esc(cardDraft(item.id, key).note)}</textarea></div>
      <div class="opts"><button class="btn good" data-choice="wait" title="Hỏi tiếp cùng job, hạn mới tính từ bây giờ">Chờ thêm một hạn</button>
        <button class="btn" data-choice="waive" title="Check tính là qua, giai đoạn đi tiếp">Miễn check</button>
        <button class="btn bad" data-choice="again" title="Kích job mới cho cùng commit rồi chờ lại">Kích lại</button></div></div>`;
  }
  if (item.kind === "approve_tool") {
    const where = p.project ? ` trong ${esc(p.project)}` : "";
    const remember = (p.suggestions || []).filter((s) => s.scope !== "exact" || (p.suggestions || []).length === 1).slice(0, 3);
    return `<div class="card" data-card="${esc(item.id)}"><div class="who">${icon("lock-closed")} AI xin chạy: ${esc(p.tool)}${p.reason ? ` · ${esc(p.reason)}` : ""}</div><pre>${esc(p.target || "")}</pre>
      <div class="opts"><button class="btn good" data-approve="1">Cho phép 1 lần</button>
        ${remember.map((s) => s.scope === "mode"
          ? `<button class="btn" data-remember="${esc(s.rule)}" title="Đổi quyền của dự án sang: Toàn quyền trong thư mục code">${icon("shield-check")} Cho phép mọi lệnh trong thư mục code${where}</button>`
          : `<button class="btn" data-remember="${esc(s.rule)}" title="Không hỏi lại lệnh này${where}">${icon("shield-check")} Luôn cho phép <code>${esc(s.rule.replace(/^\w+\(|\)$/g, ""))}</code>${where}</button>`).join("")}
        <button class="btn bad" data-approve="0">Từ chối</button></div></div>`;
  }
  return `<div class="card"><div class="who">${esc(item.kind)}</div></div>`;
}

// Proposed tickets (SI-24). The person's choices and edits live in state.drafts, so a re-render (live events)
// keeps them; they are sent with "Tạo N ticket".
function proposalDraft(item) {
  return state.drafts[item.id] ||= (item.payload?.items || []).map((it) => ({
    n: it.n, selected: true, title: it.title || "", description: it.description || "", workflow: it.workflow || "code",
    project_id: it.project_id || "", run_now: !!it.run_now,
  }));
}

const PROPOSAL_FLOWS = [["code", "code (đầy đủ)"], ["quick", "quick (sửa nhỏ)"], ["epic", "epic (phân tích → nghiệp vụ → task)"], ["research", "nghiên cứu"], ["doc", "tài liệu"], ["automation", "tự động hoá"]];

function proposalCard(item) {
  const p = item.payload || {};
  const items = p.items || [];
  const draft = proposalDraft(item);
  const chosen = new Set(draft.filter((d) => d.selected).map((d) => d.n));
  const projects = state.board.projects || [];
  const option = (value, label, on) => `<option value="${esc(value)}" ${on ? "selected" : ""}>${esc(label)}</option>`;
  const rows = items.map((it, i) => {
    const d = draft[i];
    const lost = (it.depends_on || []).filter((n) => !chosen.has(n));
    const deps = [...(it.depends_on || []).map((n) => `mục ${n}`), ...(it.blocked_by || [])];
    const choices = projects.some((x) => x.id === d.project_id) ? projects : [...projects, { id: d.project_id, name: it.project || "—" }];
    return `<div class="proposal ${d.selected ? "" : "off"}" data-n="${esc(it.n)}">
      <label class="proposal-head"><input type="checkbox" data-p="selected" ${d.selected ? "checked" : ""} aria-label="Chọn mục ${esc(it.n)}"><b>${esc(it.n)}.</b><input type="text" data-p="title" value="${esc(d.title)}" aria-label="Tiêu đề"></label>
      <textarea data-p="description" rows="3" aria-label="Mô tả / AC">${esc(d.description)}</textarea>
      <div class="why">Vì sao: ${esc(it.why)}</div>
      <div class="proposal-opts">
        <select data-p="workflow" aria-label="Quy trình">${PROPOSAL_FLOWS.map(([v, l]) => option(v, l, d.workflow === v)).join("")}</select>
        <select data-p="project_id" aria-label="Dự án">${choices.map((x) => option(x.id, x.name, x.id === d.project_id)).join("")}</select>
        <select data-p="run_now" aria-label="Chạy ngay hay để backlog">${option("1", "Chạy ngay", d.run_now)}${option("0", "Để backlog", !d.run_now)}</select>
      </div>
      ${deps.length ? `<div class="why">Phụ thuộc: ${esc(deps.join(", "))}</div>` : ""}
      ${d.selected && lost.length ? `<div class="proposal-warn">${icon("exclamation-triangle")} Bỏ phụ thuộc vào ${esc(lost.map((n) => `"${items[n - 1]?.title || n}"`).join(", "))} (không được chọn)</div>` : ""}
    </div>`;
  }).join("");
  return `<div class="card proposals" data-card="${esc(item.id)}" data-proposal>
    <div class="who">${icon("clipboard-document-list")} ${esc(p.proposed_by)} đề xuất ${items.length} ticket — ai cũng duyệt được</div>${rows}
    <div class="opts"><button class="btn good" data-propose-create ${chosen.size ? "" : "disabled"}>Tạo ${chosen.size} ticket</button><button class="btn bad" data-propose-drop>Bỏ hết</button></div></div>`;
}

// What the run after a done ticket proposes to keep (AO-78): each draft is kept or dropped; the choices live in
// state.drafts so a re-render keeps them.
const LEARNED_TYPES = { skill: "Skill", memory: "Memory", kb: "KB" };

function learnedDraft(item) {
  return state.drafts[item.id] ||= Object.fromEntries((item.payload?.items || []).map((it) => [it.n, true]));
}

function learnedCard(item) {
  const p = item.payload || {};
  const items = p.items || [];
  const draft = learnedDraft(item);
  const kept = items.filter((it) => draft[it.n]).length;
  const rows = items.map((it) => `<div class="proposal ${draft[it.n] ? "" : "off"}" data-n="${esc(it.n)}">
      <div class="proposal-head"><b>${esc(it.n)}.</b> <span class="chip">${esc(LEARNED_TYPES[it.type] || it.type)}</span> <b>${esc(it.title)}</b></div>
      <div class="why">${esc(it.text)}</div>
      <div class="opts" role="group" aria-label="Mục ${esc(it.n)}">
        <button class="btn small ${draft[it.n] ? "good" : ""}" data-learn="keep" aria-pressed="${draft[it.n]}">xác nhận</button>
        <button class="btn small ${draft[it.n] ? "" : "bad"}" data-learn="drop" aria-pressed="${!draft[it.n]}">bỏ</button>
      </div></div>`).join("");
  return `<div class="card proposals" data-card="${esc(item.id)}" data-learned>
    <div class="who">${icon("light-bulb")} AI đề xuất ghi nhớ ${items.length} mục từ ${esc(p.ticket)} — chưa vào prompt tới khi được xác nhận</div>${rows}
    <div class="opts"><button class="btn good" data-learn-save>Lưu: giữ ${kept}, bỏ ${items.length - kept}</button></div></div>`;
}

// The cards a pane shows (AO-38): those it showed keep their places, an answered one stays, new ones go last.
function paneCards(key, pending) {
  // a reload can land after the office stored an answer but before its reply: the card is no longer pending then
  const items = cardList(state.cardOrder[key], pending, { ...state.sending, ...state.answered });
  state.cardOrder[key] = items.map((item) => item.id);
  return items;
}

function doneLine(done) {
  return `<div class="card-done">${icon("check")} ${esc(answeredText(done.label, done.who))}</div>`;
}

function cardHtml(item, key) {
  const done = state.answered[item.id];
  if (done?.folded) return `<div class="card answered folded" data-card="${esc(item.id)}">${doneLine(done)}</div>`;
  return card(item, key);
}

// After the cards are drawn: an answered card not yet folded gets its line and nothing on it can be pressed; a failed
// answer shows its error inside the card (a gate card draws its own).
function paintCards(box) {
  for (const c of box.querySelectorAll("[data-card]")) {
    const done = state.answered[c.dataset.card];
    const error = state.cardDrafts[c.dataset.card]?.error;
    if (done && !done.folded) {
      c.classList.add("answered");
      for (const el of c.querySelectorAll("button, textarea, input, select")) el.disabled = true;
      c.insertAdjacentHTML("afterbegin", doneLine(done));
    } else if (state.sending[c.dataset.card]) {
      for (const button of c.querySelectorAll("button")) button.disabled = true;
    } else if (!done && error && !c.querySelector(".card-error")) {
      c.insertAdjacentHTML("beforeend", `<div class="card-error" role="alert">${icon("exclamation-triangle")} ${esc(error)}</div>`);
    }
  }
}

// The mouse is on a pane's cards: their box keeps the height it had, so a card answered or added moves no other.
// height 0: the box takes its own height again.
function pinCards(box, height) {
  box.classList.toggle("pinned", height > 0);
  box.style.height = height ? `${height}px` : "";
}

// An edit on a proposal card: kept in the draft; a checkbox re-renders the pane (count, warnings).
function proposalInput(e) {
  const el = e.target;
  const box = el.closest?.("[data-proposal]");
  if (!box || !el.dataset.p) return;
  const row = el.closest("[data-n]");
  const d = (state.drafts[box.dataset.card] || []).find((x) => String(x.n) === row.dataset.n);
  if (!d) return;
  const field = el.dataset.p;
  d[field] = field === "selected" ? el.checked : field === "run_now" ? el.value === "1" : el.value;
  if (field === "selected") {
    const key = el.closest("[data-pane]")?.dataset.pane;
    if (key) renderPane(key);
  }
}

// Repos without a code host: the office merges the branch, tests the merge result and passes the merge gate.
function mergeButton(m) {
  if (!m?.available) return "";
  const label = m.running ? "Đang merge…" : `Merge vào ${esc(m.main)}`;
  const title = m.ready ? `Merge ${m.branch} vào ${m.main}, chạy test trên kết quả merge rồi qua cổng merge` : m.reason;
  return `<button class="btn small primary" data-merge="${esc(m.main)}" title="${esc(title)}"${m.ready ? "" : " disabled"}>${label}</button>`;
}

function renderPane(key) {
  if (key === CHAT) return renderChat();
  renderInboxCards(key);
  const el = $(`.pane[data-pane="${CSS.escape(key)}"]`);
  if (el && isIde(key)) return renderIde(key, el);
  const d = state.details[key];
  if (!el) return;
  if (!d) { el.innerHTML = state.paneErrors[key] ? errorState(state.paneErrors[key], `data-retry-ticket="${esc(key)}"`) : loadingState(`Đang tải ${key}…`); return; }
  const t = d.detail.ticket;
  const st = d.stage?.status || {};
  const stages = d.stage?.template?.stages || [];
  const marks = d.stage?.marks || {}; // past | cur | skipped per stage, from the server (a ticket forced to done has no current stage)
  const steps = st.steps || [];
  const cur = steps.findIndex((s) => !s.done);
  const pending = d.detail.pending || [];
  // done/cancelled: read only, the only action is "Mở lại" (stage status has no "cancelled": use the ticket's)
  const closed = ["done", "cancelled"].includes(t.status);
  const history = state.tl[key] === "history";
  const gateOpen = pending.some((x) => x.kind === "approve_stage");
  const shown = paneCards(key, pending);
  const box = $(".cards", el);
  const keep = { focus: focusOf(el), cards: box?.scrollTop || 0, height: state.overCards === key ? box?.getBoundingClientRect().height || 0 : 0 };
  el.innerHTML = `
    <div class="pane-head">
      <div class="pane-title"><span class="key">${esc(t.key)}</span><span class="title">${esc(t.title)}</span>
        <button class="btn small" data-ide-open="ticket:${esc(t.key)}" title="Mở thư mục làm việc của ticket: xem, sửa, xem thay đổi">${icon("code-bracket")} Code</button>
        ${closed ? `<span class="chip ${esc(t.status)}">${t.status === "cancelled" ? "Đã huỷ" : "Đã xong"} · ${esc(st.stage_title || "")}</span>`
          : `<span class="chip ${esc(st.status)}">${esc(st.stage_title || "")} · ${esc(labelSaysMore(st) ? st.status_label : STATUS_LABEL[st.status] || st.status || "")}</span>${waitChip(paneWait(key))}`}</div>
      <div class="stepper">${stages.map((s) => `<span class="${marks[s.id] || ""}" title="${esc(s.id)}${marks[s.id] === "skipped" ? " · bỏ qua" : ""}">${esc(s.title || s.id)}${s.gate ? ` <b class="gate">${icon("hand-raised")}</b>` : ""}</span>`).join("→")}</div>
      <div class="pane-meta">
        ${st.who?.length ? `<span>chờ ${esc(st.who.join(", "))}</span>` : ""}
        ${steps.length ? `<span>bước ${st.steps_done}/${steps.length}</span>` : ""}
        <span>lần ${st.attempt || 1}</span><span title="stage: lần chạy hiện tại của giai đoạn · ticket: mọi lần chạy của ticket, kể cả review (cùng phạm vi với $)">stage ${usageText(st.usage)} · ticket ${usageText(st.ticket_usage)}${cacheHitText(st.ticket_usage) ? ` · ${cacheHitText(st.ticket_usage)}` : ""}${st.usage?.credits ? ` · ${Number(st.usage.credits).toFixed(2)} credit` : ""}${unmeasuredNote(st.ticket_usage)}</span>
        ${budgetChip(d.stage?.budget)}
        ${t.jira_url ? `<a href="${esc(t.jira_url)}" target="_blank" rel="noreferrer">${esc(t.jira_key)}</a>` : ""}
        ${t.pr_url ? `<a href="${esc(t.pr_url)}" target="_blank" rel="noreferrer">PR</a>` : ""}
        ${closed ? `<span class="pane-controls"><button class="btn small primary" data-reopen title="Đưa ticket về một giai đoạn để AI làm tiếp">${icon("arrow-uturn-left")} Mở lại</button>
          <button class="btn small" data-force title="Đặt trạng thái bất kỳ, bỏ qua quy tắc chuyển (cần lý do)">Ép trạng thái</button></span>` : `<span class="pane-controls">
          ${st.status === "paused" ? `<button class="btn small" data-cmd="resume">${icon("play")} Tiếp</button>` : `<button class="btn small" data-cmd="pause">${icon("pause")} Dừng</button>`}
          <button class="btn small" data-cmd="retry" title="Làm lại giai đoạn" aria-label="Làm lại giai đoạn">${icon("arrow-path")}</button>
          ${st.queue_position >= 2 ? `<button class="btn small" data-cmd="front" title="Chạy việc này trước các việc khác trong hàng khi dự án rảnh (không ngắt việc đang chạy)">${icon("chevron-double-up")} Đưa lên đầu hàng</button>` : ""}
          ${mergeButton(d.stage?.merge)}
          ${t.stage === "pr" ? `<button class="btn small" data-cmd="merged">PR đã merge</button>` : ""}
          ${t.stage_template === "code" && ["understand", "plan"].includes(t.stage) ? `<button class="btn small" data-cmd="quick" title="Việc nhỏ: 1 ghi chú ngắn, 1 lần duyệt">${icon("arrows-right-left")} Sửa nhỏ</button>` : ""}
          ${t.stage_template === "quick" && ["scope", "build"].includes(t.stage) ? `<button class="btn small" data-cmd="full" title="Quy trình đầy đủ: requirements, plan, kiến thức">${icon("arrows-right-left")} Đầy đủ</button>` : ""}
          <button class="btn small" data-ticket-checks title="Ticket này chạy test liên quan hay toàn bộ, có chạy check mutant và flaky không">Kiểm tra${t.checks_json ? " •" : ""}</button>
          <button class="btn small" data-ticket-models title="Model và effort của ticket này và của từng bước; áp dụng từ lượt sau">${esc(modelChip(t.models_json))}</button>
          <select class="btn small" data-ticket-priority title="Ưu tiên: khi có chỗ chạy, ticket ưu tiên cao được chạy trước (${esc(priorityLabel(t.priority))})">${priorityOptions(t.priority)}</select>
          <button class="btn small" data-force title="Đặt trạng thái bất kỳ, bỏ qua quy tắc chuyển (cần lý do). Ép done: các giai đoạn còn lại được bỏ qua">Ép trạng thái</button>
        </span>`}
      </div>
    </div>
    ${forceForm(t)}
    ${steps.length ? `<div class="steps">${steps.map((s, i) => `<div class="s ${s.done ? "done" : i === cur ? "cur" : ""}">${icon(s.done ? "check-circle" : i === cur ? "play" : "stop")} ${esc(s.text)}</div>`).join("")}</div>` : ""}
    ${closed ? "" : checkList(d, t)}
    ${closed ? "" : ciPanel(d.stage?.ci)}
    ${t.stage === "pr" || closed ? reviewList(d.stage?.review) + reviewAcList(d.stage?.review_acs) + uiEvidenceList(d.stage?.ui_evidence, t.key) : ""}
    ${docPanel(d, t)}
    ${linkPanel(d, t)}
    ${(state.docAlerts[key] || []).map((a, i) => `<div class="doc-alert" role="alert">${icon("exclamation-triangle", "warn")} <span>Tài liệu <b>${esc(a.key)}</b> đã duyệt hiện <b>${esc(DOC_STATE_VI[a.state] || a.state)}</b>: ${esc(DOC_ACTION_VI[a.action] || DOC_ACTION_VI.notify_author)}
      </span><button class="x" data-alert-x="${i}" title="Đã biết" aria-label="Đã biết">${icon("x-mark")}</button></div>`).join("")}
    ${closed ? "" : runError(d.detail.runs)}
    <div class="tl-head"><button class="toggle ${history ? "" : "on"}" data-tl="all">Hoạt động + lịch sử</button><button class="toggle ${history ? "on" : ""}" data-tl="history" title="Ai duyệt, ai gửi, ai trả lại, điểm lệch được chấp nhận, thông báo của hệ thống, lời mọi người viết">Lịch sử (${(d.detail.comments || []).length})</button></div>
    <div class="timeline">${renderTimeline(timeline(key)) || `<div class="empty">${history ? "Chưa có lịch sử." : "Chưa có hoạt động."}</div>`}${history || closed ? "" : nowLine(key)}</div>
    ${shown.length ? `<div class="cards">${shown.map((item) => cardHtml(item, key)).join("")}</div>` : ""}
    ${closed ? "" : `<div class="composer"><textarea placeholder="${gateOpen ? "Hỏi hoặc chỉ dẫn cho AI… (đang có thẻ duyệt: AI đọc sau khi thẻ được trả lời)" : "Chỉ dẫn cho AI… Enter để gửi, Shift+Enter xuống dòng"}" data-steer>${esc(state.steer[key] || "")}</textarea><button class="btn primary" data-send>Gửi</button></div>`}`;
  const tl = $(".timeline", el);
  tl.scrollTop = tl.scrollHeight;
  const cards = $(".cards", el);
  if (cards) {
    paintCards(cards);
    pinCards(cards, keep.height);
    cards.scrollTop = keep.cards;
  }
  refocus(el, keep.focus);
}

const DOC_STATE_VI = { khop: "khớp", lech: "lệch", cu: "cũ", loi: "lỗi", chua_kiem: "chưa kiểm" };
const DOC_ACTION_VI = { revise: "giai đoạn viết tài liệu này được mở lại.", reopen_gate: "cổng duyệt được mở lại.", notify_author: "người viết xem lại và cập nhật nếu cần." };

// What the person is typing in survives a re-render: which field has the focus and where the caret is.
function focusOf(el) {
  const a = document.activeElement;
  if (!a || !el.contains(a)) return null;
  let caret = null;
  try { caret = [a.selectionStart, a.selectionEnd]; } catch { caret = null; } // a checkbox has no caret
  return { card: a.closest("[data-card]")?.dataset.card, d: a.dataset.d, di: a.dataset.di || "", p: a.dataset.p, n: a.closest("[data-n]")?.dataset.n, steer: a.hasAttribute("data-steer"), caret };
}

function refocus(el, f) {
  if (!f) return;
  const c = f.card ? $(`[data-card="${CSS.escape(f.card)}"]`, el) : null;
  const target = f.steer ? $("[data-steer]", el)
    : c && f.d ? [...c.querySelectorAll("[data-d]")].find((x) => x.dataset.d === f.d && (x.dataset.di || "") === f.di)
    : c && f.p ? [...c.querySelectorAll("[data-p]")].find((x) => x.dataset.p === f.p && x.closest("[data-n]")?.dataset.n === f.n) : null;
  if (!target) return;
  target.focus({ preventScroll: true });
  try { if (f.caret && f.caret[0] != null) target.setSelectionRange(f.caret[0], f.caret[1]); } catch { /* not a text field */ }
}

// ---- side panel ----------------------------------------------------------------------------------------------

async function renderSide() {
  const side = $("#side");
  const key = state.focus;
  side.hidden = !key || isIde(key);  // an IDE tab has its own tree and changes
  if (side.hidden) return;
  side.classList.toggle("rail", !state.side);
  if (!state.side) {
    // hidden panel: one icon per view on the right edge, a click opens the panel on that view
    side.innerHTML = `<nav class="side-rail" aria-label="Mở bảng bên">${SIDES.map(([id, label, ic]) =>
      `<button class="toggle" data-side="${id}" title="${esc(`${label} (${id})`)}" aria-label="${esc(label)}">${icon(ic)}</button>`).join("")}</nav>`;
    return;
  }
  side.innerHTML = `<div class="side-tabs">${SIDES.map(([id, label, ic]) =>
    // the open view says its name; the others are icons with a tooltip, so the row fits a narrow panel
    `<button class="toggle ${state.side === id ? "on" : ""}" data-side="${id}" title="${esc(`${label} (${id})`)}" aria-label="${esc(label)}">${icon(ic)}${state.side === id ? `<span>${esc(label)}</span>` : ""}</button>`).join("")}
    <button class="toggle side-hide" data-side="${esc(state.side)}" title="Ẩn bảng bên" aria-label="Ẩn bảng bên">${icon("chevron-double-right")}</button></div>
    <div class="side-body">Đang tải…</div>`;
  const body = $(".side-body", side);
  try {
    if (state.side === "files" || state.side === "changes") {
      const c = await api(`/api/tickets/${key}/changes`);
      if (!c.git) { body.innerHTML = `<div class="empty">Workspace không phải git worktree.</div>`; return; }
      if (state.side === "files") {
        body.innerHTML = `<div class="kv"><dt>branch</dt><dd><code>${esc(c.branch)}</code></dd><dt>base</dt><dd>${esc(c.base)}</dd></div><hr>` +
          (c.files.map((f) => `<div class="file"><span class="p">${esc(f.path)}</span>${f.untracked ? `<span class="add">mới</span>` : `<span class="add">+${f.added}</span><span class="del">−${f.removed}</span>`}</div>`).join("") || `<div class="empty">Chưa có thay đổi.</div>`);
      } else {
        body.innerHTML = `<pre class="diff">${c.diff.split("\n").map((l) => `<span class="${l.startsWith("+") && !l.startsWith("+++") ? "a" : l.startsWith("-") && !l.startsWith("---") ? "d" : l.startsWith("@@") ? "h" : ""}">${esc(l) || " "}</span>`).join("")}</pre>` || `<div class="empty">Chưa có thay đổi.</div>`;
      }
    } else if (state.side === "dossier") {
      const docs = state.details[key]?.detail.documents || [];
      // one document at a time, in the order people read them; the dossier (the ticket's log) comes last
      const rank = (k) => { const i = DOC_ORDER.indexOf(k); return i < 0 ? DOC_ORDER.length : i; };
      docs.sort((a, b) => rank(a.key) - rank(b.key));
      const shown = docs.find((d) => d.key === state.docTab[key]) || docs[0];
      const tabs = docs.map((d) => `<button class="toggle ${d === shown ? "on" : ""}" data-doc-tab="${esc(d.key)}" data-doc-key="${esc(key)}">${esc(DOC_TITLE[d.key] || d.key)}</button>`).join("");
      body.innerHTML = shown ? `<div class="doc-tabs">${tabs}</div><div class="doc"><h2>${esc(DOC_TITLE[shown.key] || shown.key)} <span class="chip">bản ${shown.revision}${shown.approved_revision ? ` · duyệt bản ${shown.approved_revision}` : ""}</span>
        <button class="btn small" data-doc-open="${esc(shown.key)}" data-doc-key="${esc(key)}" title="Đọc rộng hơn" aria-label="Đọc rộng hơn">${icon("arrows-pointing-out")}</button></h2>${md(shown.body, { key })}</div>` : `<div class="empty">Chưa có tài liệu.</div>`;
    } else if (state.side === "sources") {
      const list = await api(`/api/tickets/${key}/sources`);
      body.innerHTML = list.map((s) => sourceRow(key, s)).join("") || `<div class="empty">Ticket không nhắc nguồn nào.</div>`;
    } else if (state.side === "rules") {
      const r = await api(`/api/tickets/${key}/rules`);
      const block = (title, list) => list.length ? `<h3>${title}</h3>` + list.map((x) => `<div class="rule"><div class="h"><b>${esc(x.id)}</b><span class="chip">${esc(x.scope)}</span><span>${esc(x.title)}</span></div>${x.body ? `<div class="b">${esc(x.body)}</div>` : ""}</div>`).join("") : "";
      body.innerHTML = block("Guidelines", r.guidelines) + block("Checks", r.checks) + block("Policies", r.policies) + block("Gates", r.gates) || `<div class="empty">Chưa có rule nào áp dụng.</div>`;
    } else if (state.side === "access") {
      const [grants, artifacts] = await Promise.all([api(`/api/tickets/${key}/access`), api(`/api/tickets/${key}/artifacts`)]);
      body.innerHTML = `<h3>Quyền đang có</h3>` + (grants.map((g) => `<div class="rule"><div class="h"><b>${esc(g.resource.name)}</b><span class="chip">${esc(g.grant.level)}</span><span>đến ${esc(g.grant.expires_at.slice(0, 16).replace("T", " "))}</span>
        <button class="btn small bad" data-revoke="${esc(g.grant.id)}">Thu hồi</button></div></div>`).join("") || `<div class="empty">Không có.</div>`) +
        `<h3>Bằng chứng (ảnh, video, báo cáo)</h3>` + (artifacts.map((a) => `<div class="file"><span class="p">${esc(a.kind)} · ${esc(String(a.ref).split(/[\\/]/).pop())}</span><span>${esc((a.metadata || {}).note || "")}</span></div>`).join("") || `<div class="empty">Không có.</div>`);
    }
  } catch (e) {
    body.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

// The ticket's documents as tabs of the Dossier pane, in reading order
const DOC_ORDER = ["requirements", "plan", "test-cases", "handoff", "pr-description", "report", "document", "kb-draft", "dossier"];
const DOC_TITLE = { requirements: "Yêu cầu", plan: "Thiết kế", "test-cases": "Test case", handoff: "Bàn giao", "pr-description": "PR", "kb-draft": "Kiến thức", dossier: "Nhật ký" };

const SOURCE_KIND = { ticket: "ticket", jira: "Jira", file: "file", url: "URL", comment: "comment" };

// One source of the ticket (SI-39): kind, target with its place kept next to it, status with the reason or error.
function sourceRow(key, s) {
  const place = s.locator ? `<span class="src-loc">${s.locator.startsWith("§") ? " " : ""}${esc(s.locator)}</span>` : "";
  let target = `<span class="src-ref">${esc(s.ref)}</span>${place}`;
  if (s.kind === "file") target = `<a href="#" class="src-ref" data-src-file="${esc(s.ref)}" data-src-key="${esc(key)}" data-src-loc="${esc(s.locator)}">${esc(s.ref)}${place}</a>`;
  else if (s.kind === "ticket" && s.link) target = `<a href="#" class="src-ref" data-open="${esc(s.link)}">${esc(s.ref)}</a>`;
  else if (s.kind === "url" && s.link) target = `<a class="src-ref" href="${esc(s.link)}" target="_blank" rel="noopener noreferrer">${esc(s.ref)}</a>`;
  const note = s.reason || s.error;
  return `<div class="src"><div class="h"><span class="chip">${esc(SOURCE_KIND[s.kind] || s.kind)}</span>${target}<span class="chip src-${esc(s.status)}">${esc(s.label)}</span></div>` +
    (s.title ? `<div class="b">${esc(s.title)}</div>` : "") + (note ? `<div class="b src-note">${esc(note)}</div>` : "") + `</div>`;
}

// A source file with line numbers, scrolled to the line of `:120` / `#L10-L20` (the lines are highlighted).
async function openSourceFile(key, path, locator) {
  // a source of the ticket, else a file one of its documents cites on a "Nguồn:" line
  const f = await api(`/api/tickets/${encodeURIComponent(key)}/sources/file?path=${encodeURIComponent(path)}`)
    .catch(() => api(`/api/tickets/${encodeURIComponent(key)}/documents/source?path=${encodeURIComponent(path)}`));
  const m = /^(?::|#L)(\d+)(?:-L?(\d+))?$/.exec(locator || "");
  const from = m ? Number(m[1]) : 0;
  const to = m ? Number(m[2] || m[1]) : 0;
  const lines = f.text.split("\n").map((l, i) => `<span class="ln${i + 1 >= from && i + 1 <= to ? " hl" : ""}" data-line="${i + 1}"><i>${i + 1}</i>${esc(l) || " "}</span>`).join("\n");
  const body = sheet(`${path}${locator || ""}`, `<pre class="src-file">${lines}</pre>` + (f.truncated ? `<div class="empty">Chỉ hiện 512 KB đầu.</div>` : ""));
  if (from) $(`[data-line="${from}"]`, body)?.scrollIntoView({ block: "center" });
}

// ---- reading a document before approving it ---------------------------------------------------------------------------

function flashAnchor(root, id) {
  const el = [...root.querySelectorAll("[data-anchor]")].find((x) => x.dataset.anchor === id);
  if (!el) return false;
  el.scrollIntoView({ block: "center" });
  el.classList.add("flash");
  setTimeout(() => el.classList.remove("flash"), 1600);
  return true;
}

async function openDoc(key, docKey, anchor) {
  const detail = state.details[key]?.detail || await api(`/api/tickets/${encodeURIComponent(key)}`);
  const doc = (detail.documents || []).find((x) => x.key === docKey);
  if (!doc) throw new Error(`${key} không có tài liệu ${docKey}`);
  const older = doc.approved_revision && doc.approved_revision < doc.revision ? "bản đã duyệt" : doc.revision > 1 ? "bản trước" : "";
  const body = sheet(`${key} · ${doc.key} · bản ${doc.revision}${doc.approved_revision ? ` (đã duyệt bản ${doc.approved_revision})` : " (chưa duyệt)"}`,
    `${older ? `<div class="opts"><button class="btn small" data-doc-diff="${esc(doc.key)}" data-doc-key="${esc(key)}">Thay đổi so với ${older}</button></div>` : ""}
    <div class="doc reading">${md(doc.body, { key })}</div>`);
  if (anchor) flashAnchor(body, anchor);
}

// "Thay đổi so với bản đã duyệt / đã trả lại": items added, changed, removed by id, then the rest line by line.
async function openDocDiff(key, docKey, from) {
  const v = await api(`/api/tickets/${encodeURIComponent(key)}/documents/${encodeURIComponent(docKey)}/diff${from ? `?from=${encodeURIComponent(from)}` : ""}`);
  const label = { added: ["good", "Thêm"], changed: ["warn", "Đổi"], removed: ["bad", "Bỏ"] };
  const items = v.items.map((it) => `<div class="diff-item"><div class="h"><span class="chip ${label[it.change][0]}">${label[it.change][1]}</span> <b>${esc(it.id)}</b> ${esc(it.title)}</div>
    ${it.change === "changed" ? `<div class="cols"><div><div class="rev">Bản ${esc(v.from)}</div><pre class="old">${esc(it.old)}</pre></div><div><div class="rev">Bản ${esc(v.to)}</div><pre class="new">${esc(it.new)}</pre></div></div>`
      : `<pre class="${it.change === "added" ? "new" : "old"}">${esc(it.new || it.old)}</pre>`}</div>`).join("");
  const rest = v.rest.length ? `<h3>Phần còn lại (theo dòng)</h3><pre class="diff">${v.rest.map((l) => `<span class="${l.startsWith("+") ? "a" : l.startsWith("-") ? "d" : l.startsWith("@@") ? "h" : ""}">${esc(l) || " "}</span>`).join("")}</pre>` : "";
  sheet(`${key} · ${docKey}: bản ${v.from} → bản ${v.to} (so với ${v.basis})`,
    `<div class="opts"><button class="btn small" data-doc-open="${esc(docKey)}" data-doc-key="${esc(key)}">${icon("document-text")} Đọc bản ${esc(v.to)}</button></div>
    ${v.same ? `<div class="empty">Hai bản giống nhau.</div>` : `${items ? `<h3>Mục thay đổi (${v.items.length})</h3>${items}` : `<div class="rev">Không mục nào (REQ, AC, C…) thay đổi.</div>`}${rest}`}`);
}

// A link to an item ("Truy vết: AC-1.1", "AO-4/REQ-2"): in the document being read, else in another document of that ticket.
async function gotoItem(link) {
  const id = link.dataset.goto;
  const here = link.closest(".doc") || document;
  if (!link.dataset.gotoTicket && flashAnchor(here, id)) return;
  const key = link.dataset.gotoTicket || link.dataset.gotoFrom;
  if (!key) { toast(`Không thấy mục ${id} trong tài liệu này`, true); return; }
  const detail = state.details[key]?.detail || await api(`/api/tickets/${encodeURIComponent(key)}`);
  const at = new RegExp(`^\\s*(?:#{1,6}\\s+|[-*]\\s+)(?:\\*\\*|__)?${id.replace(/[.]/g, "\\.")}(?![\\w.-])`, "m");
  const doc = (detail.documents || []).find((x) => at.test(x.body));
  if (!doc) { toast(`Không thấy mục ${id} trong tài liệu của ${key}`, true); return; }
  await openDoc(key, doc.key, id);
}

// ---- first run checklist -------------------------------------------------------------------------------------

// The attribute that opens each first step's page (AO-103 AC-13).
const WELCOME_OPEN = { project: "data-welcome-project", model: "data-model-providers", task: "data-new" };

async function renderWelcome() {
  const box = $("#welcome");
  if (!box) return;
  if (localStorage.getItem(HIDDEN_KEY)) { box.innerHTML = ""; return; }
  const [s, adapters] = await Promise.all([api("/api/setup"), api("/api/connections")]);
  const runnable = runnableModel(s, adapters);
  if (!showWelcome({ projects: s.projects.length, runnable, hidden: false })) { box.innerHTML = ""; return; }
  const steps = welcomeSteps({ projects: s.projects.length, runnable, tickets: state.board.tickets.length });
  box.innerHTML = `<div class="checklist" data-welcome><div class="checklist-head"><h2>Bắt đầu</h2><button class="btn small" data-welcome-hide title="Không hiện lại trên trình duyệt này">Ẩn</button></div>
    ${steps.map((step, i) => `<div class="step ${step.done ? "ok" : ""}" data-step="${step.id}"><span class="tick">${step.done ? icon("check-circle") : `<b>${i + 1}</b>`}</span><span class="name">${esc(step.label)}</span>
      <button class="btn ${step.done ? "" : "primary"}" ${WELCOME_OPEN[step.id]}>${esc(step.button)}</button></div>`).join("")}
    <div class="hint">Mọi thứ đều chỉnh được trong Cài đặt.</div></div>`;
}

// ---- overlay pages -------------------------------------------------------------------------------------------

function closeSheet() {
  $("#overlay").hidden = true;
  if (!paneKeys().length) act(async () => { await loadBoard(); renderPanes(); }); // the start checklist reflects what was just set up
}

// A UI evidence picture over the whole page (AO-103 AC-8): its own size, at most the window; the close button, Esc or
// the dark background close it and leave the pane as it was.
function openLightbox(src, title) {
  closeLightbox();
  document.body.insertAdjacentHTML("beforeend", `<div id="lightbox" role="dialog" aria-modal="true" aria-label="${esc(title)}">
    <div class="lightbox-head"><span>${esc(title)}</span><button class="icon-btn" data-lightbox-close aria-label="Đóng ảnh" title="Đóng (Esc)">${icon("x-mark")}</button></div>
    <img src="${esc(src)}" alt="${esc(title)}"></div>`);
  const box = $("#lightbox");
  box.addEventListener("click", (e) => { if (e.target === box) closeLightbox(); });
  $("[data-lightbox-close]", box).focus();
}

function closeLightbox() {
  $("#lightbox")?.remove();
}

function sheet(title, html) {
  const o = $("#overlay");
  o.hidden = false;
  o.innerHTML = `<div class="sheet"><div class="sheet-head"><h2>${esc(title)}</h2><button class="btn" data-close-sheet>Đóng</button></div><div class="sheet-body">${html}</div></div>`;
  return $(".sheet-body", o);
}

async function pageNewTask() {
  const [team, setup] = await Promise.all([api("/api/team"), aiSetup()]);
  const body = sheet("Giao việc mới cho AI", `
    <div class="form">
      <label>Tiêu đề<input data-f="title" placeholder="vd. Hoàn tiền cho đơn VIP trong 60 ngày"></label>
      <label title="Quy trình quyết định các giai đoạn, ai duyệt ở đâu và tài liệu nào phải có. Không giới hạn kỹ năng của AI.">Quy trình<select data-f="template">${team.templates.map((t) => `<option value="${esc(t)}">${esc((team.template_titles || {})[t] || t)}</option>`).join("")}</select></label>
      <label>Repo / dự án<select data-f="project_id"><option value="">— (không có repo)</option>${setup.projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("")}</select></label>
      <label>Người yêu cầu<input data-f="owner_user_id" placeholder="tên (để trống = ${esc(meName())})"></label>
      <label>Khi người chưa trả lời<select data-f="mode"><option value="wait">Chờ</option><option value="assume">Làm theo giả định</option></select></label>
      <label title="Khi có chỗ chạy, ticket ưu tiên cao được chạy trước; không ngắt việc đang chạy">Ưu tiên<select data-f="priority">${priorityOptions()}</select></label>
      <label title="Đổi được sau trên ticket, cho cả ticket hoặc từng bước">Model${modelField(`<select data-f="model">${modelOptions(setup.ai, "", `Theo Cài đặt › AI (${setup.ai.model})`)}</select>`)}</label>
      <label>Effort<select data-f="effort">${effortOptions(setup.ai, "", "", `Theo Cài đặt › AI (${setup.ai.effort || "mặc định"})`)}</select></label>
    </div>
    <label>Mô tả<textarea data-f="description" rows="6" placeholder="Bối cảnh, mong muốn, link Jira/Confluence…"></textarea></label>
    <p class="hint">Quy trình chỉ quyết định các bước (giai đoạn, ai duyệt, tài liệu bắt buộc), không giới hạn việc AI làm: AI vẫn dùng mọi skill, rule và kiến thức
      dù việc thuộc loại nào, và đổi được quy trình giữa chừng bằng nút ${icon("arrows-right-left")} trên ticket. Chưa biết chọn gì thì kể việc trong chat, AI chọn giúp.</p>
    <div><button class="btn primary" data-create-task>Giao cho AI</button> <button class="btn" data-chat-home>${icon("chat-bubble-left-right")} Kể trong chat</button></div>`);
  body.dataset.page = "new";
}

// What the ticket spent against its cost caps (AO-24); red from 80%.
function budgetChip(b) {
  if (!b || (!b.spent_usd && !b.cap_usd && !b.stage_cap_usd)) return "";
  const cap = b.cap_usd ? ` / ${formatCost(Number(b.cap_usd))}` : "";
  const stage = b.stage_cap_usd ? ` · lượt này ${formatCost(Number(b.stage_spent_usd))} / ${formatCost(Number(b.stage_cap_usd))}` : "";
  return `<span title="Chi phí đã tiêu so với trần (Cài đặt › Kiểm tra, hoặc nút Kiểm tra của ticket)"${b.percent >= 80 ? ' style="color:var(--red,#c0392b)"' : ""}>${formatCost(Number(b.spent_usd))}${cap}${stage}</span>`;
}

// The test checks of one ticket: each choice follows the office settings unless the ticket sets its own.
async function pageTicketChecks(key) {
  const office = (await api("/api/setup")).tests || {};
  let own = {};
  try { own = JSON.parse(state.details[key]?.detail.ticket.checks_json || "{}"); } catch { own = {}; }
  const onOff = (v) => (v ? "bật" : "tắt");
  const flagSel = (name, label) => `<label>${label}<select data-tc="${name}">
      <option value="" ${own[name] === undefined ? "selected" : ""}>Theo cài đặt chung (đang ${onOff(office[name])})</option>
      <option value="on" ${own[name] === true ? "selected" : ""}>Bật cho ticket này</option>
      <option value="off" ${own[name] === false ? "selected" : ""}>Tắt cho ticket này</option></select></label>`;
  const body = sheet(`Kiểm tra của ${key}`, `<div class="form">
      <label>Test chạy ở mỗi vòng<select data-tc="test_scope">
        <option value="" ${own.test_scope ? "" : "selected"}>Theo cài đặt chung (đang ${office.scope === "all" ? "toàn bộ" : office.scope === "touched" ? "chỉ test mới hoặc đã sửa" : "test liên quan"})</option>
        <option value="touched" ${own.test_scope === "touched" ? "selected" : ""}>Chỉ file test mới hoặc đã sửa của nhánh</option>
        <option value="changed" ${own.test_scope === "changed" ? "selected" : ""}>Chỉ test liên quan tới thay đổi</option>
        <option value="all" ${own.test_scope === "all" ? "selected" : ""}>Toàn bộ test</option></select></label>
      ${flagSel("repo:test", "Chạy test ở bước Làm (repo:test)")}
      ${flagSel("tests_catch_change", "Check mutant (tests_catch_change)")}
      ${flagSel("flaky_rerun", "Check flaky (flaky_rerun, bước PR)")}
      ${flagSel("merge_test", "Chạy test lúc merge")}
      ${flagSel("merge_gate", "Chốt nhanh lúc merge (khi không chạy toàn bộ test)")}
      <label>Số vòng sửa check tối đa trước khi gọi người<input type="number" min="0" step="1" data-tc="round_limit" value="${esc(own.round_limit ?? "")}"
        placeholder="Theo cài đặt chung (đang ${esc(roundLimitText(office.round_limit))})"></label>
      <label>Trần chi phí của ticket này (USD; để trống = theo cài đặt chung, 0 = không giới hạn)<input type="number" min="0" step="0.5" data-tc="cost_cap_usd" value="${own.cost_cap_usd ?? ""}"></label>
    </div>
    <p class="hint">Chỉ áp cho ticket này, từ vòng kiểm tra kế tiếp. Check đang chạy dở không bị dừng.</p>
    <div><button class="btn primary" data-save-ticket-checks="${esc(key)}">Lưu</button></div>`);
  body.dataset.page = "ticket-checks";
}

// The model and effort of one ticket and of each stage of its workflow (AO-10): a stage without its own follows the
// ticket, a ticket without its own follows Settings › AI. Each row saves alone.
async function pageTicketModels(key) {
  const ai = (await aiSetup()).ai;
  const d = state.details[key];
  let own = {};
  try { own = JSON.parse(d?.detail.ticket.models_json || "{}"); } catch { own = {}; }
  const office = `Cài đặt › AI (${ai.model}${ai.effort ? ` · ${ai.effort}` : ""})`;
  const ticketLabel = own.model ? `ticket (${own.model}${own.effort ? ` · ${own.effort}` : ""})` : office;
  const row = (stage, title, chosen, follow) => `<tr><td>${esc(title)}</td>
      <td>${modelField(`<select data-tm-model="${esc(stage)}" aria-label="Model · ${esc(title)}">${modelOptions(ai, chosen.model || "", `Theo ${follow}`)}</select>`)}</td>
      <td><select data-tm-effort="${esc(stage)}" aria-label="Effort · ${esc(title)}">${effortOptions(ai, chosen.model, chosen.effort, `Theo ${follow}`)}</select></td>
      <td><button class="btn small primary" data-save-ticket-model="${esc(key)}" data-stage="${esc(stage)}">Lưu</button></td></tr>`;
  const stages = d?.stage?.template?.stages || [];
  const body = sheet(`Model của ${key}`, `<table class="list"><tr><th></th><th>Model</th><th>Effort</th><th></th></tr>
      ${row("", "Cả ticket", own, office)}
      ${stages.map((s) => row(s.id, `Bước ${s.title || s.id}`, (own.stages || {})[s.id] || {}, ticketLabel)).join("")}</table>
    <p class="hint">Áp dụng từ lượt sau: lượt đang chạy làm xong với model cũ. Cùng Claude hoặc cùng Kiro thì làm tiếp phiên của bước; đổi Claude ↔ Kiro thì mở phiên mới, nạp lại từ dossier.</p>`);
  body.dataset.page = "ticket-models";
}

function roundLimitText(limit) {
  return limit ? `${limit} vòng` : "không giới hạn";
}

// "Mở lại" a closed ticket: back to a stage (up to where it ended) with a required reason; default build.
function pageReopen(key) {
  const d = state.details[key];
  const stages = d?.stage?.template?.stages || [];
  const end = stages.findIndex((s) => s.id === d?.detail.ticket.stage);
  const choices = end >= 0 ? stages.slice(0, end + 1) : stages;
  const pick = choices.some((s) => s.id === "build") ? "build" : choices[0]?.id;
  const body = sheet(`Mở lại ${key}`, `<div class="reopen">
    <label>Quay về giai đoạn<select data-reopen-stage>${choices.map((s) => `<option value="${esc(s.id)}" ${s.id === pick ? "selected" : ""}>${esc(s.title || s.id)}</option>`).join("")}</select></label>
    <label>Lý do (bắt buộc)<textarea data-reopen-text rows="4" placeholder="vd. thiếu test cho trường hợp huỷ đơn"></textarea></label>
    <div><button class="btn primary" data-reopen-send="${esc(key)}">Mở lại</button></div></div>`);
  body.dataset.page = "reopen";
}

// "Cần tôi" (AO-52): each ticket waiting for the viewer with its cards, answered right here. A box is a [data-pane]
// of its ticket, so the cards' buttons work as on the ticket's pane; renderPane(key) draws it again.
async function pageInbox() {
  const mine = inboxTickets(state.board.tickets);
  await Promise.all(mine.map((t) => loadTicket(t.ticket)));
  const body = sheet("Cần tôi", mine.map((t) => `<div class="inbox-item">
      <div><a href="#" data-open="${esc(t.ticket)}">${esc(t.ticket)} · ${esc(t.title)}</a> <span class="hint">${esc(t.stage_title || t.status_label)}</span></div>
      <div class="cards" data-pane="${esc(t.ticket)}" data-inbox="${esc(t.ticket)}"></div></div>`).join("") || `<div class="empty">Không có gì đang chờ bạn.</div>`);
  body.dataset.page = "inbox";
  for (const t of mine) renderInboxCards(t.ticket);
}

function renderInboxCards(key) {
  const box = $(`#overlay [data-inbox="${CSS.escape(key)}"]`);
  if (!box) return;
  const cards = paneCards(key, state.details[key]?.detail.pending || []);
  // the AI stopped for a person without a card: its last comment, on the ticket, says what for
  box.innerHTML = cards.map((item) => cardHtml(item, key)).join("") || `<div class="hint">AI đang chờ người: mở ticket để xem.</div>`;
  paintCards(box);
}

// Outcome numbers (AO-31): computed by the office from what it already stores; one project or all, a number of days.
async function pageMetrics(project = "", days = 30) {
  const m = await api(`/api/metrics?project=${encodeURIComponent(project)}&days=${days}`);
  const n = (v, unit = "") => (v === null || v === undefined ? "—" : `${v}${unit}`);
  const tile = (label, value, hint = "") => `<div style="padding:10px 14px;flex:1 1 170px;border:1px solid var(--line,#3334);border-radius:8px"><div class="hint">${esc(label)}</div><div style="font-size:1.5em;font-weight:600">${esc(String(value))}</div><div class="hint">${esc(hint)}</div></div>`;
  const pt = m.per_ticket || {};
  sheet("Số đo kết quả", `
    <div class="form">
      <label>Dự án<select data-metrics="project"><option value="">Tất cả</option>${(m.projects || []).map((p) => `<option value="${esc(p.id)}" ${p.id === project ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select></label>
      <label>Khoảng thời gian<select data-metrics="days">${[7, 30, 90, 365].map((d) => `<option value="${d}" ${d === Number(days) ? "selected" : ""}>${d} ngày gần đây</option>`).join("")}</select></label>
    </div>
    <p class="hint">Tính trên ${m.tickets} ticket chạy theo quy trình có thay đổi trong khoảng này. Trung vị chi phí và thời gian chỉ tính ticket đã xong.</p>
    <div style="display:flex;flex-wrap:wrap;gap:10px">
      ${tile("Đã đóng", m.closed, `${m.done} xong · ${m.cancelled} huỷ · ${m.open} đang mở`)}
      ${tile("Tỉ lệ merge", n(m.merge_rate, "%"), `${m.merged} merge / ${m.done} ticket xong`)}
      ${tile("Bị mở lại", n(m.reopen_rate, "%"), `${m.reopened} ticket`)}
      ${tile("Chi phí trung vị / ticket", pt.cost_usd_median == null ? "—" : formatCost(pt.cost_usd_median), `tổng ${pt.cost_usd_total == null ? "—" : formatCost(pt.cost_usd_total)}`)}
      ${tile("AI làm trung vị / ticket", n(pt.ai_minutes_median, " phút"), `từ lúc tạo tới lúc đóng: ${n(pt.lead_hours_median, " giờ")}`)}
      ${tile("Cổng bị từ chối", m.gates_rejected, `trên ${m.gates_answered} lần trả lời cổng`)}
      ${tile("Miễn check / ép trạng thái", `${m.waived} / ${m.forced}`)}
      ${tile("Vòng check fail / ticket", n(m.failed_rounds_per_ticket))}
      ${tile("Finding của reviewer được sửa", n(m.review?.fix_rate, "%"), `${m.review?.fixed || 0}/${m.review?.findings || 0} · ${m.review?.wontfix || 0} không sửa · ${m.review?.out_of_scope || 0} ngoài phạm vi`)}
    </div>
    ${trackingSection(m.tracking || {}, tile, n)}
    <h3>Theo giai đoạn</h3>
    <table class="list"><tr><th>Giai đoạn</th><th>Ticket</th><th>Lượt</th><th>Lượt / ticket</th><th>Chi phí trung vị</th><th>Thời gian trung vị</th><th>Cổng bị từ chối</th></tr>
      ${(m.stages || []).map((s) => `<tr><td>${esc(s.stage)}</td><td>${s.tickets}</td><td>${s.attempts}</td><td>${s.attempts_per_ticket}</td><td>${s.cost_usd_median == null ? "—" : formatCost(s.cost_usd_median)}</td><td>${n(s.minutes_median, " phút")}</td><td>${s.rejected}</td></tr>`).join("") || '<tr><td colspan="7">Chưa có dữ liệu</td></tr>'}</table>
    <h3>Check fail nhiều nhất</h3>
    <table class="list"><tr><th>Check</th><th>Số lần fail</th><th>Số lần chạy</th><th>Tỉ lệ fail</th></tr>
      ${(m.checks || []).map((c) => `<tr><td>${esc(c.check)}</td><td>${c.failed}</td><td>${c.runs}</td><td>${n(c.fail_rate, "%")}</td></tr>`).join("") || '<tr><td colspan="4">Không có check nào fail</td></tr>'}</table>
    <h3>Thời gian chờ theo lý do</h3>
    <p class="hint">Thời gian ticket không chạy vì office giữ lại hoặc chờ người, chỉ tính phần nằm trong khoảng ngày đã chọn.</p>
    <table class="list" data-waits="reasons"><tr><th>Lý do</th><th>Giờ chờ</th><th>Số lần</th></tr>
      ${reasonRows(m.waits).map((r) => `<tr><td>${esc(r.label)}</td><td>${r.hours}</td><td>${r.count}</td></tr>`).join("")}</table>
    <h3>Thời gian chờ theo ticket</h3>
    <table class="list" data-waits="tickets"><tr><th>Ticket</th><th>Giờ chờ</th><th>Chờ lâu nhất vì</th></tr>
      ${ticketRows(m.waits).map((t) => `<tr><td>${esc(t.key)}</td><td>${t.hours}</td><td>${esc(t.top)}</td></tr>`).join("") || '<tr><td colspan="3">Chưa có dữ liệu</td></tr>'}</table>`);
}

// The numbers AO-78 is judged by: what an understand run costs, what the run after a ticket proposes and costs, and
// how much of what the team knows the stage prompts were given and used.
function trackingSection(tr, tile, n) {
  const cost = (v) => (v == null ? "—" : formatCost(v));
  const d = tr.drafts || {};
  const c = tr.context || {};
  return `<h3>Chỉ số theo dõi</h3>
    <div style="display:flex;flex-wrap:wrap;gap:10px" data-tracking>
      ${tile("$ / run understand", cost(tr.understand_cost_usd), `mục tiêu ≤ $0,36 · ${tr.understand_runs || 0} run`)}
      ${tile("Tool call / run understand", n(tr.understand_tool_calls), "mục tiêu ≤ 11")}
      ${tile("Skill + KB nháp / 3 ticket xong", n(tr.drafts_per_3_done), `mục tiêu ≥ 1 · ${d.skill || 0} skill · ${d.kb || 0} KB · ${d.memory || 0} memory / ${tr.done || 0} ticket`)}
      ${tile("Chi phí run nền / ticket", cost(tr.learn_cost_usd), `mục tiêu ≤ $0,10 · ${tr.learn_runs || 0} run`)}
    </div>
    <table class="list" data-tracking="context"><tr><th>Loại</th><th>Đưa vào prompt</th><th>Được dùng</th></tr>
      <tr><td>Memory</td><td>${c.memories || 0}</td><td>—</td></tr>
      <tr><td>KB</td><td>${c.kb || 0}</td><td>—</td></tr>
      <tr><td>Skill</td><td>${c.skills || 0}</td><td>${c.skills_used || 0}</td></tr>
      <tr><td>Ticket tương tự</td><td>${c.similar || 0}</td><td>${c.similar_used || 0}</td></tr></table>`;
}

async function pageRules() {
  const rules = await api("/api/rules");
  const scopeName = (scope) => (scope === "global" ? "Toàn bộ" : scope);
  sheet("Rules", `
    <div class="form">
      <label>Tiêu đề<input data-r="title" placeholder="vd. Test Java dùng JUnit 5 + AssertJ"></label>
      <label>Loại<select data-r="kind"><option>guideline</option><option>check</option><option>policy</option><option>gate</option></select></label>
      <label>Giai đoạn<input data-r="stage" value="any"></label>
      <label>${FILES_LABEL}<input data-r="files" placeholder="vd. src/web/**, db/** (guideline, check; trống = mọi file)"></label>
    </div>
    <label>Nội dung (guideline) / spec JSON (check, policy, gate)<textarea data-r="body" rows="4" placeholder='guideline: viết thường · check: {"cmd": ["mvn","-q","verify"]} · policy: {"deny_patterns": ["--force"]} · gate: {"when": {"paths": ["db/migrations/**"]}}'></textarea></label>
    <div><button class="btn primary" data-add-rule>Thêm rule</button></div>
    <table class="list"><tr><th>Id</th><th>Loại</th><th>Phạm vi · stage</th><th>Tiêu đề</th><th>Trạng thái</th><th></th></tr>
    ${rules.map((r) => `<tr><td>${esc(r.id)} v${r.version}</td><td>${esc(r.kind)}</td><td>${esc(scopeName(r.scope))} · ${esc(r.stage)}</td><td><a href="#" data-rule-open="${esc(r.id)}">${esc(r.title)}</a>${r.source ? ` <span class="chip">${esc(r.source)}</span>` : ""}${rulePaths(r) ? ` <span class="chip">${esc(rulePaths(r))}</span>` : ""}${ruleFiles(r) ? ` <span class="chip" title="${FILES_LABEL}">${esc(ruleFiles(r))}</span>` : ""}</td><td>${esc(r.status)}</td>
      <td>${r.status !== "active" ? `<button class="btn small good" data-rule-approve="${esc(r.id)}">Duyệt</button>` : ""}${r.status !== "disabled" ? `<button class="btn small" data-rule-disable="${esc(r.id)}">Tắt</button>` : ""}</td></tr>`).join("")}</table>`);
}

const rulePaths = (r) => ((r.spec?.when || {}).paths || []).join(", ");
const FILES_LABEL = "Chỉ nạp khi AI đụng file (glob)";
const FILE_KINDS = ["guideline", "check"]; // the kinds that may have spec.files

// One rule: its text as the AI gets it, and a form to change it (a save makes a new version).
async function pageRule(id, edit = false) {
  const { rule: r, versions } = await api(`/api/rules/${id}`);
  const guide = r.kind === "guideline";
  const head = `<div class="rev">${esc(r.id)} v${r.version} · ${esc(r.kind)} · ${esc(r.scope === "global" ? "Toàn bộ" : r.scope)} · bước: ${esc(r.stage)} · ${esc(r.status)}${rulePaths(r) ? ` · chỉ áp cho repo có file: ${esc(rulePaths(r))}` : ""}${ruleFiles(r) ? ` · chỉ nạp khi AI đụng file: ${esc(ruleFiles(r))}` : ""}</div>`;
  const withGlob = FILE_KINDS.includes(r.kind);
  const back = `<button class="btn" data-page="rules">${icon("arrow-left")} Danh sách</button>`;
  if (!edit) {
    const spec = guide ? "" : `<pre>${esc(JSON.stringify(r.spec, null, 2))}</pre>`;
    const hist = versions.length > 1 ? `<div class="rev">Các bản: ${versions.map((v) => `v${v.version}${v.updated_at ? ` (${esc(String(v.updated_at).slice(0, 10))})` : ""}`).join(" · ")}</div>` : "";
    return sheet(r.title, `${head}<div class="doc">${md(r.body || "")}</div>${spec}${hist}<div>${back} <button class="btn primary" data-rule-edit="${esc(r.id)}">Sửa</button></div>`);
  }
  sheet(`Sửa ${r.id}`, `${head}
    <div class="form">
      <label class="grow">Tiêu đề<input data-re="title" value="${esc(r.title)}"></label>
      <label>Bước (any, hoặc understand,plan,build,pr,close)<input data-re="stage" value="${esc(r.stage)}"></label>
      ${guide ? `<label>Chỉ áp cho repo có file (vd. *.py, *.java; để trống = mọi repo)<input data-re="paths" value="${esc(rulePaths(r))}"></label>` : ""}
      ${withGlob ? `<label>${FILES_LABEL} (vd. src/web/**; để trống = mọi file)<input data-re="files" value="${esc(ruleFiles(r))}"></label>` : ""}
    </div>
    ${guide ? `<label>Nội dung (AI đọc tối đa 2.200 ký tự đầu)<textarea data-re="body" rows="20">${esc(r.body || "")}</textarea></label>`
      : `<label>Spec JSON<textarea data-re="spec" rows="12">${esc(JSON.stringify(withGlob ? withFiles(r.spec, []) : r.spec, null, 2))}</textarea></label>`}
    <div>${back} <button class="btn primary" data-rule-save="${esc(r.id)}" data-rule-kind="${esc(r.kind)}">Lưu bản mới</button></div>`);
}

// ---- connections: every adapter the office knows, connected or not --------------------------------------------------

const CAP_LABEL = { docs: "đọc tài liệu", tracker: "issue", wiki: "trang wiki", code_read: "đọc code", code_pr: "pull request", webhook: "webhook" };
const HEALTH = { ok: ["good", "hoạt động"], degraded: ["warn", "chập chờn"], error: ["bad", "lỗi"], unconfigured: ["", "chưa cấu hình"] };
// an example for a list field, by its name in the adapter's config
const LIST_EXAMPLE = { projects: "PAY, CORE", spaces: "PAY, ARCH", repos: "PAY/*, PAY/ledger-api", schemas: "BOND, REF", allow: "DOC-, docs/*.md", args: "-y, @acme/docs-mcp", fetch: "svn, cat, svn://host/docs/{ref}" };

const KEEP_SECRET = "•••"; // a secret already stored, as the MCP box shows it: sent back unchanged, it is kept
// MCP fields the page manages itself (the pasted server, its secrets, the tools that run unattended): not in "Nâng cao"
const MCP_MANAGED = new Set(["server", "allowed_tools", "auth", "auth_header", "secret_env"]);

function configField(k, spec, current, required) {
  const val = (v) => (v === undefined || v === null ? "" : typeof v === "object" ? (Array.isArray(v) && v.every((x) => typeof x !== "object") ? v.join(", ") : JSON.stringify(v)) : String(v));
  const kind = spec.type === "boolean" ? "bool" : spec.type === "array" ? "list" : spec.type === "integer" || spec.type === "number" ? "num" : spec.type === "object" || spec.$ref || spec.additionalProperties || spec.anyOf ? "json" : "text";
  const input = kind === "bool"
    ? `<input type="checkbox" data-cfg="${esc(k)}" data-kind="bool" ${current ? "checked" : ""}>`
    : `<input type="text" data-cfg="${esc(k)}" data-kind="${kind}" value="${esc(val(current))}" title="${esc(spec.description || "")}" placeholder="${kind === "list" ? `vd. ${esc(LIST_EXAMPLE[k] || "A, B")} (cách nhau bằng dấu phẩy)` : kind === "json" ? "JSON" : ""}">`;
  return `<label title="${esc(spec.description || "")}">${esc(k)}${required ? " *" : ""}${input}</label>`;
}

function secretField(k, c, optional) {
  return `<label>${esc(k)} (bí mật${optional ? ", không bắt buộc" : ""})<input type="password" data-sec="${esc(k)}" autocomplete="new-password" placeholder="${c ? "để trống = giữ nguyên" : optional ? "không bắt buộc" : ""}"></label>`;
}

// What the MCP box shows for a saved server: its JSON, secrets as •••.
function mcpPasteText(config) {
  const s = config?.server || {};
  if (s.type && s.type !== "stdio") {
    const headers = { ...(s.headers || {}) };
    if (config.auth === "bearer") headers.Authorization = KEEP_SECRET;
    else if (config.auth === "header" && config.auth_header) headers[config.auth_header] = KEEP_SECRET;
    return JSON.stringify({ type: s.type, url: s.url, ...(Object.keys(headers).length ? { headers } : {}) }, null, 2);
  }
  const env = { ...(s.env || {}) };
  for (const name of Object.keys(config?.secret_env || {})) env[name] = KEEP_SECRET;
  return JSON.stringify({ command: s.command, args: s.args || [], ...(Object.keys(env).length ? { env } : {}) }, null, 2);
}

// A server as people copy it: a URL, a command line (npx -y @acme/mcp), or the JSON of Claude / Cursor / VS Code
// ({"mcpServers": {"x": {...}}}, {"servers": {...}}, {"x": {...}} or the entry itself).
function parseMcpPaste(text) {
  const t = text.trim();
  if (!t) throw new Error("Dán địa chỉ, JSON hoặc lệnh chạy MCP server");
  if (/^https?:\/\//i.test(t)) return { type: /\/sse\/?$/i.test(t) ? "sse" : "http", url: t };
  if (!t.startsWith("{")) {
    const parts = t.match(/"[^"]*"|'[^']*'|\S+/g).map((p) => p.replace(/^["']|["']$/g, ""));
    return { type: "stdio", command: parts[0], args: parts.slice(1), env: {} };
  }
  let j;
  try { j = JSON.parse(t); } catch (e) { throw new Error(`JSON không đọc được: ${e.message}`); }
  j = j.mcpServers || j.servers || j;
  if (!j.command && !j.url && !j.type) {
    const entries = Object.values(j).filter((v) => v && typeof v === "object");
    if (entries.length !== 1) throw new Error("JSON có nhiều server: mỗi kết nối là một server, dán từng cái");
    j = entries[0];
  }
  const kind = String(j.type || j.transport || "").toLowerCase();
  const remote = j.url || ["http", "sse", "streamable-http", "streamablehttp", "remote"].includes(kind);
  if (remote) return { type: kind === "sse" ? "sse" : "http", url: j.url || "", headers: j.headers || {} };
  return { type: "stdio", command: j.command || "", args: j.args || [], env: Object.fromEntries(Object.entries(j.env || {}).map(([k, v]) => [k, String(v)])) };
}

function connectionForm(a, c) {
  const props = a.config_schema?.properties || {};
  const required = new Set(a.config_schema?.required || []);
  const current = (k, spec) => (c ? c.config?.[k] : spec.default);
  const mcp = a.name === "mcp";
  const optional = new Set(a.optional_secret_fields || []);
  // the form shows what is needed; everything else waits under "Nâng cao"
  const basic = mcp ? [] : Object.entries(props).filter(([k]) => k !== "write" && required.has(k));
  const advanced = Object.entries(props).filter(([k]) => k !== "write" && !required.has(k) && !(mcp && MCP_MANAGED.has(k)));
  const secretNames = a.secret_fields || [];
  // a model provider's key is optional only for a local server: it still belongs with the address (AO-72)
  const basicSecrets = mcp ? [] : secretNames.filter((k) => !optional.has(k) || (secretNames.every((n) => optional.has(n)) && (k === "token" || k === "api_key")));
  const advancedSecrets = mcp ? secretNames.filter((k) => k !== "token") : secretNames.filter((k) => !basicSecrets.includes(k));
  const needs = Object.entries(a.required_scopes || {}).filter(([, v]) => (v || []).length).map(([cap, v]) => `${CAP_LABEL[cap] || cap}: ${v.join(", ")}`);
  const advancedHtml = advanced.map(([k, spec]) => configField(k, spec, current(k, spec), false)).join("") + advancedSecrets.map((k) => secretField(k, c, true)).join("");
  return `<div class="conn-form" data-conn-form data-use="${esc(a.name)}" ${mcp && c ? `data-allowed="${esc(JSON.stringify(c.config?.allowed_tools || []))}"` : ""}>
    ${needs.length ? `<div class="rev">Quyền token cần có — ${esc(needs.join(" · "))}</div>` : ""}
    <div class="form">
      <label>Id *<input type="text" data-c="id" value="${esc(c?.id || "")}" ${c ? "readonly" : ""} placeholder="vd. ${esc(a.name.split("_")[0])}-pay"></label>
      <label class="wide">Mô tả cho AI: chứa gì, khi nào nên dùng<textarea data-c="description" rows="2" placeholder="vd. Spec và nghiệp vụ của team Thanh toán (hoàn tiền, đối soát). Dùng khi việc liên quan tới thanh toán.">${esc(c?.description || "")}</textarea></label>
      ${mcp ? `<label class="wide">Server: dán địa chỉ, JSON (Claude / Cursor / VS Code) hoặc lệnh chạy
          <textarea data-mcp-paste rows="5" class="mono" placeholder='https://mcp.acme.example/mcp
hoặc  npx -y @modelcontextprotocol/server-github
hoặc  {"mcpServers": {"github": {"command": "npx", "args": ["-y", "…"], "env": {"GITHUB_TOKEN": "…"}}}}'>${c ? esc(mcpPasteText(c.config)) : ""}</textarea></label>
        <label>Token (nếu server cần, gửi dạng Bearer)<input type="password" data-sec="token" autocomplete="new-password" placeholder="${c ? "để trống = giữ nguyên" : "không bắt buộc"}"></label>` : ""}
      ${basic.map(([k, spec]) => configField(k, spec, current(k, spec), true)).join("")}${basicSecrets.map((k) => secretField(k, c, optional.has(k))).join("")}
      ${mcp ? "" : `<label><span><input type="checkbox" data-c="write" ${c?.write ? "checked" : ""}> Cho phép ghi (bình luận, tạo PR, xuất bản)</span></label>`}
      <label><span><input type="checkbox" data-c="enabled" ${!c || c.enabled ? "checked" : ""}> Bật</span></label>
    </div>
    ${mcp ? `<div class="rev">Token trong env / header được tự tách ra lưu riêng, không nằm trong cấu hình.</div>` : ""}
    ${advancedHtml ? `<details class="advanced"><summary>Nâng cao${mcp ? ": dùng làm nguồn tài liệu cho office tự đọc" : ""}</summary><div class="form">${advancedHtml}</div></details>` : ""}
    <div class="opts"><button class="btn primary" data-conn-save>Lưu</button>${c ? `<button class="btn" data-conn-test="${esc(c.id)}">Kiểm tra kết nối</button>${mcp ? `<button class="btn" data-conn-tools="${esc(c.id)}">Tool</button>` : ""}<button class="btn bad" data-conn-remove="${esc(c.id)}">Gỡ</button>` : ""}</div>
    ${mcp && c ? `<div data-tools-box="${esc(c.id)}"></div>` : ""}
  </div>`;
}

// The tools of an MCP connection: a tick = runs without asking a person. A pattern (get_*) is kept when every tool it
// covers stays ticked, so a tool the server adds later is covered too.
const globRe = (g) => new RegExp(`^${g.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*").replace(/\?/g, ".")}$`);

async function showMcpTools(id) {
  const box = $(`[data-tools-box="${CSS.escape(id)}"]`);
  if (!box) return;
  box.innerHTML = `<div class="empty">Đang hỏi server danh sách tool…</div>`;
  const r = await api(`/api/connections/${encodeURIComponent(id)}/tools`, { method: "POST" });
  const auto = (name) => r.allowed_tools.some((g) => globRe(g).test(name));
  box.dataset.allowed = JSON.stringify(r.allowed_tools);
  box.dataset.suggested = JSON.stringify(r.suggested);
  box.innerHTML = `<div class="tools-head"><b>${r.tools.length} tool</b> <span class="rev">đánh dấu = AI tự chạy, không hỏi; bỏ trống = hỏi người trước</span>
      <button class="btn small" data-tools-pick="readonly">Chọn tool chỉ đọc</button><button class="btn small" data-tools-pick="none">Bỏ hết</button></div>
    <div class="tools-list">${r.tools.map((t) => `<label class="tool-row"><input type="checkbox" data-tool="${esc(t.name)}" ${auto(t.name) ? "checked" : ""}>
      <code>${esc(t.name)}</code><span class="rev">${esc(t.description)}</span></label>`).join("") || `<div class="empty">Server không có tool nào.</div>`}</div>
    <div class="opts"><button class="btn primary" data-tools-save="${esc(id)}">Lưu</button></div>`;
}

function pickedTools(box) {
  const rows = [...box.querySelectorAll("[data-tool]")];
  const checked = new Set(rows.filter((x) => x.checked).map((x) => x.dataset.tool));
  const names = rows.map((x) => x.dataset.tool);
  const keep = JSON.parse(box.dataset.allowed || "[]").filter((g) => {
    const covered = names.filter((n) => globRe(g).test(n));
    return covered.length && covered.every((n) => checked.has(n));
  });
  const byGlob = (n) => keep.some((g) => globRe(g).test(n));
  return [...keep, ...[...checked].filter((n) => !byGlob(n))];
}

// The Connections page: a grid of every kind of system with its logo in its brand colour (a CSS class, .brand-<name>
// in team.css: the page's CSP blocks inline styles). A kind holds any number of connections, each with a description
// people write for the AI. Kinds not listed here get a plug icon and their own title.
const ADAPTER_LOOK = {
  jira_cloud: { label: "Jira", svg: `<path fill="currentColor" d="M11.6 2h9.9a.5.5 0 0 1 .5.5v9.9a4.6 4.6 0 0 1-4.6-4.6V6.6h-1.9A3.9 3.9 0 0 1 11.6 2Z"/><path fill="currentColor" opacity=".8" d="M6.9 6.7h9.9a.5.5 0 0 1 .5.5v9.9a4.6 4.6 0 0 1-4.6-4.6v-1.2h-1.9a3.9 3.9 0 0 1-3.9-4.6Z"/><path fill="currentColor" opacity=".6" d="M2.2 11.4h9.9a.5.5 0 0 1 .5.5v9.9A4.6 4.6 0 0 1 8 17.2V16H6.1a3.9 3.9 0 0 1-3.9-4.6Z"/>` },
  confluence_cloud: { label: "Confluence", svg: `<path fill="currentColor" d="M2.7 17.3c-.2.4-.5.9-.7 1.2a.6.6 0 0 0 .2.8l4 2.4a.6.6 0 0 0 .8-.2l.6-1.1c1.6-2.6 3.2-2.3 6.1-.9l4 1.9a.6.6 0 0 0 .8-.3l1.9-4.3a.6.6 0 0 0-.3-.7c-.8-.4-2.5-1.2-4-1.9-5.4-2.6-10-2.4-13.4 3.1Z"/><path fill="currentColor" opacity=".75" d="M21.3 6.7c.2-.4.5-.9.7-1.2a.6.6 0 0 0-.2-.8l-4-2.4a.6.6 0 0 0-.8.2l-.6 1.1c-1.6 2.6-3.2 2.3-6.1.9l-4-1.9a.6.6 0 0 0-.8.3L3.6 7.2a.6.6 0 0 0 .3.7c.8.4 2.5 1.2 4 1.9 5.4 2.6 10 2.4 13.4-3.1Z"/>` },
  github: { label: "GitHub", svg: `<path fill="currentColor" d="M12 .3a12 12 0 0 0-3.8 23.4c.6.1.8-.3.8-.6v-2c-3.3.7-4-1.6-4-1.6-.6-1.4-1.4-1.8-1.4-1.8-1-.7.1-.7.1-.7 1.2.1 1.8 1.2 1.8 1.2 1.1 1.8 2.8 1.3 3.5 1 0-.8.4-1.3.7-1.6-2.7-.3-5.5-1.3-5.5-5.9 0-1.3.5-2.4 1.2-3.2 0-.3-.5-1.5.2-3.2 0 0 1-.3 3.3 1.2a11.5 11.5 0 0 1 6 0C17.3 4.7 18.3 5 18.3 5c.7 1.7.2 2.9.1 3.2.8.8 1.2 1.9 1.2 3.2 0 4.6-2.8 5.6-5.5 5.9.5.4.9 1.1.9 2.2v3.3c0 .3.1.7.8.6A12 12 0 0 0 12 .3"/>` },
  bitbucket_cloud: { label: "Bitbucket Cloud", svg: `<path fill="currentColor" d="M2.6 3h18.8a.6.6 0 0 1 .6.7l-2.6 16.1a.8.8 0 0 1-.8.7H5.4a.8.8 0 0 1-.8-.7L2 3.7a.6.6 0 0 1 .6-.7Zm7.1 11.6h4.6l1.1-6.2H8.6Z"/>` },
  bitbucket_server: { label: "Bitbucket Server", svg: `<path fill="currentColor" d="M2.6 3h18.8a.6.6 0 0 1 .6.7l-2.6 16.1a.8.8 0 0 1-.8.7H5.4a.8.8 0 0 1-.8-.7L2 3.7a.6.6 0 0 1 .6-.7Zm7.1 11.6h4.6l1.1-6.2H8.6Z"/>` },
  http: { label: "HTTP / REST API", svg: `<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path d="M3 12h18M12 3c2.8 3 2.8 15 0 18M12 3c-2.8 3-2.8 15 0 18" fill="none" stroke="currentColor" stroke-width="2"/>` },
  command: { label: "Lệnh CLI", svg: `<rect x="2.5" y="4" width="19" height="16" rx="2.5" fill="none" stroke="currentColor" stroke-width="2"/><path d="m6.5 9 3 3-3 3M12 15h5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>` },
  mcp: { label: "MCP server", svg: `<path d="M9 3v5M15 3v5M6.5 8h11v3.5a5.5 5.5 0 0 1-11 0ZM12 17v4" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>` },
};
const PLUG_SVG = ADAPTER_LOOK.mcp.svg;
// tab: "configured" | "all"; open: the kind whose connections show; focus: the connection opened at once (AO-72)
const connUi = { tab: null, open: null, adding: false, focus: null };
const MODEL_USES = new Set([PROVIDER_USE]);  // the kinds of the Model AI group

function adapterLogo(name) {
  const look = ADAPTER_LOOK[name];
  return `<span class="adapter-logo brand-${esc(look ? name : "other")}"><svg viewBox="0 0 24 24" aria-hidden="true">${look?.svg || PLUG_SVG}</svg></span>`;
}

const adapterName = (a) => ADAPTER_LOOK[a.name]?.label || a.title || a.name;

function adapterTile(a) {
  const n = (a.connections || []).length;
  const broken = (a.connections || []).some((c) => c.enabled && c.health?.state === "error");
  return `<div class="tile ${n ? "on" : ""} ${connUi.open === a.name ? "open" : ""}">
    <button class="tile-main" data-conn-open="${esc(a.name)}" title="${esc(a.title || a.name)}">${adapterLogo(a.name)}<span class="tile-name">${esc(adapterName(a))}</span>
      ${n ? `<span class="tag ${broken ? "bad" : "good"}">${broken ? "lỗi" : "đã cấu hình"}${n > 1 ? ` · ${n}` : ""}</span>` : ""}</button>
    <button class="tile-add" data-conn-add="${esc(a.name)}" title="Thêm kết nối ${esc(adapterName(a))}" aria-label="Thêm kết nối ${esc(adapterName(a))}">${icon("plus")}</button>
  </div>`;
}

// The models a provider connection holds (AO-69 config.models), refreshed by "Lấy danh sách model" (GET /models).
function providerModels(c) {
  const models = Object.entries(c.config?.models || {});
  const price = (m) => (m.input_price == null || m.output_price == null ? "—" : `$${m.input_price} / $${m.output_price}`);
  const rows = models.map(([id, m]) => `<tr><td><code>${esc(id)}</code></td><td>${m.context_window ?? "—"}</td><td>${price(m)}</td>
      <td>${[m.tools !== false && "tool", m.vision && "vision", m.reasoning && "reasoning"].filter(Boolean).join(", ")}</td></tr>`).join("");
  return `<div class="provider-models"><div class="opts"><b>${models.length} model</b>
      <button class="btn small" data-conn-test="${esc(c.id)}">${icon("arrow-path")} Lấy danh sách model</button></div>
    ${rows ? `<table class="list"><tr><th>Model</th><th>Context</th><th>Giá vào / ra mỗi 1M</th><th>Hỗ trợ</th></tr>${rows}</table>`
      : `<div class="empty">Chưa có model: bấm "Lấy danh sách model" hoặc thêm tay ở mục Nâng cao.</div>`}</div>`;
}

function adapterDetail(a) {
  const conns = (a.connections || []).map((c) => {
    const [cls, label] = HEALTH[c.health?.state] || HEALTH.unconfigured;
    const extra = a.name === PROVIDER_USE ? providerModels(c) : "";
    return `<details class="conn" data-conn-id="${esc(c.id)}" ${connUi.focus === c.id ? "open" : ""}><summary><span class="dot ${cls}"></span><b>${esc(c.id)}</b> <span class="chip ${cls}">${label}</span>
      <span class="rev">${c.enabled ? "" : "đang tắt · "}${a.name === "mcp" ? `tự chạy: ${esc((c.config?.allowed_tools || []).join(", ") || "không tool nào")}` : c.write ? "được ghi" : "chỉ đọc"}${c.health?.identity ? ` · ${esc(c.health.identity)}` : ""}</span>
      <div class="conn-desc ${c.description ? "" : "missing"}">${esc(c.description || "Chưa có mô tả: AI sẽ không biết khi nào nên đọc kết nối này.")}</div>
      ${c.health?.state === "error" && c.health?.detail ? `<div class="rev">${esc(c.health.detail)}</div>` : ""}</summary>${extra}${connectionForm(a, c)}</details>`;
  }).join("");
  const adding = connUi.adding || !conns;
  return `<div class="conn-detail">
    <div class="conn-detail-head">${adapterLogo(a.name)}<b>${esc(adapterName(a))}</b>${a.error ? `<span class="rev">${esc(a.error)}</span>` : ""}
      <button class="btn small" data-conn-close>Đóng</button></div>
    ${conns}
    <details class="conn add" ${adding ? "open" : ""}><summary>+ Thêm</summary>${connectionForm(a, null)}</details>
  </div>`;
}

// Model AI (AO-72, AO-101): Claude, the ready-made providers, LLM servers found on this machine, the CLIs, then the
// providers declared by hand; kept above the systems the AI reads and writes
function modelGroupHtml(models, { setup, catalog, local, clis }) {
  const connected = new Set(models.flatMap((a) => (a.connections || []).map((c) => c.id)));
  return `<section class="conn-group" data-conn-group="models"><h3>Model AI</h3>
    <p class="hint">Model của mọi thẻ dưới đây hiện ở mọi bộ chọn model, kể cả "Model theo stage" ở Cài đặt › AI.</p>
    ${local.map(localCard).join("")}
    <div class="model-cards">${claudeCard(setup.connections.claude_token, setup.connections.claude_api_key)}</div>
    <h4>Nhà cung cấp API</h4>${catalogBar(catalog)}
    <div class="model-cards">${catalog.templates.map((t) => templateCard(t, connected.has(t.id))).join("")}</div>
    <h4>CLI agent</h4><div class="model-cards">${clis.map(cliCard).join("")}</div>
    <h4>Tự khai (OpenAI-compatible: LiteLLM proxy, server riêng…)</h4>
    <div class="tile-grid">${models.map(adapterTile).join("")}</div></section>`;
}

async function pageConnections() {
  // a machine without a local server or a CLI check that fails must not hide the page: those two fall back to none
  const [all, setup, catalog, local, clis] = await Promise.all([api("/api/connections"), api("/api/setup"), api("/api/model-catalog"),
    api("/api/connections/local").catch(() => []), api("/api/setup/clis").catch(() => [])]);
  const models = all.filter((a) => MODEL_USES.has(a.name));
  const adapters = all.filter((a) => !MODEL_USES.has(a.name));
  state.modelTemplates = catalog.templates;
  state.localModels = local;
  const modelGroup = modelGroupHtml(models, { setup, catalog, local, clis });
  const configured = adapters.filter((a) => (a.connections || []).length);
  connUi.tab ||= configured.length ? "configured" : "all";
  const shown = connUi.tab === "configured" ? configured : adapters;
  const open = all.find((a) => a.name === connUi.open);
  const tabs = `<h3>Hệ thống AI đọc và ghi</h3><div class="conn-tabs">
    <button class="${connUi.tab === "configured" ? "on" : ""}" data-conn-tab="configured">Đã cấu hình <span class="n">${configured.length}</span></button>
    <button class="${connUi.tab === "all" ? "on" : ""}" data-conn-tab="all">Tất cả <span class="n">${adapters.length}</span></button></div>`;
  // a command line or a raw HTTP API is wired by hand (regex, paths): kept apart unless already in use
  const ADVANCED = new Set(["command", "http"]);
  const main = connUi.tab === "all" ? shown.filter((a) => !ADVANCED.has(a.name) || (a.connections || []).length) : shown;
  const extra = connUi.tab === "all" ? shown.filter((a) => !main.includes(a)) : [];
  const grid = shown.length ? `<div class="tile-grid">${main.map(adapterTile).join("")}</div>`
      + (extra.length ? `<details class="tile-more" ${extra.some((a) => a.name === connUi.open) ? "open" : ""}><summary>Nâng cao: tự nối bằng lệnh CLI hoặc HTTP API</summary><div class="tile-grid">${extra.map(adapterTile).join("")}</div></details>` : "")
    : `<div class="empty">Chưa cấu hình kết nối nào. <button class="link" data-conn-tab="all">Xem tất cả</button></div>`;
  const detail = open ? adapterDetail(open) : "";
  const modelsOpen = open && MODEL_USES.has(open.name);
  sheet("Kết nối", modelGroup + (modelsOpen ? detail : "") + tabs + grid + (modelsOpen ? "" : detail));
  const focused = connUi.focus && $(`[data-conn-id="${CSS.escape(connUi.focus)}"]`);
  (focused || (open && $(".conn-detail")))?.scrollIntoView({ block: "nearest" });
}

// ---- the document standard, layer by layer: office → team → project → epic ---------------------------------------

const RULE_LEVEL = { "": "theo lớp trên", error: "lỗi (chặn duyệt)", warn: "cảnh báo", off: "tắt" };

async function pageStandard(scope = "office") {
  const v = await api(`/api/doc-profile?scope=${encodeURIComponent(scope)}`);
  const own = v.profile || { pack: null, rules: {} };
  const layer = v.scope === "office" ? "chung" : v.scope.startsWith("ticket:") ? `epic / ticket ${v.scope.split(":")[1]}` : v.scope;
  const inherited = (v.inherited || []).map((p) => [p.pack ? `pack ${p.pack}` : "", ...Object.entries(p.rules || {}).map(([k, l]) => `${k}: ${l}`)].filter(Boolean).join(", ")).filter(Boolean);
  const names = new Set([...v.rules.map((r) => r.id), ...Object.keys(own.rules || {})]);
  const rows = [...names].sort().map((id) => {
    const rule = v.rules.find((r) => r.id === id);
    const mine = (own.rules || {})[id] || "";
    return `<tr><td><code>${esc(id)}</code></td><td class="rev">${esc(rule?.type || "")}</td><td>${esc(rule ? RULE_LEVEL[rule.severity] || rule.severity : "tắt")}</td>
      <td><select data-std-rule="${esc(id)}">${Object.entries(RULE_LEVEL).map(([val, label]) => `<option value="${val}" ${mine === val ? "selected" : ""}>${esc(label)}</option>`).join("")}</select></td></tr>`;
  }).join("");
  sheet("Chuẩn tài liệu", `<p class="rev">Mỗi lớp chỉ ghi phần khác với lớp trên: chung → project → epic. Lưu xong có hiệu lực ở lần kiểm kế tiếp.</p>
    <div data-std-form data-scope="${esc(v.scope)}"><div class="form">
      <label>Lớp<b>${esc(layer)}</b></label>
      <label>Bộ chuẩn (pack)<select data-std-pack><option value="">theo lớp trên</option>${(v.packs || []).map((p) => `<option value="${esc(p)}" ${own.pack === p ? "selected" : ""}>${esc(p)}</option>`).join("")}</select></label></div>
      <div class="rev">Đang dùng: <b>${esc(v.pack.name)}</b> v${esc(v.pack.version)} · luồng: ${esc((v.pack.flows || []).join(", "))}${inherited.length ? ` · lớp trên đã đổi: ${esc(inherited.join(" | "))}` : ""}</div>
      <table class="list"><thead><tr><th>Luật</th><th>Kiểu</th><th>Hiện là</th><th>Lớp này đặt</th></tr></thead><tbody>${rows}</tbody></table>
    </div>
    <div class="opts"><button class="btn primary" data-std-save>Lưu</button>${v.profile ? `<button class="btn" data-std-clear>Bỏ lớp này</button>` : ""}</div>
    <div data-pack-box><div class="empty">Đang tải nội dung bộ chuẩn…</div></div>`);
  const current = own.pack || [...(v.inherited || [])].reverse().find((p) => p.pack)?.pack || "default";
  await renderPackBox(current, v.scope, own);
}

// The content of the pack in use: templates, the AI's instructions, review criteria, pack.yaml. The built-in pack is
// read-only: "Tạo bản riêng" makes one that extends it, for this layer.
async function renderPackBox(name, scope, own) {
  const box = $("[data-pack-box]");
  if (!box) return;
  const p = await api(`/api/doc-pack?name=${encodeURIComponent(name)}`);
  const ro = p.editable ? "" : "readonly";
  const docs = p.doc_types.map((d) => `<details class="pack-part"><summary><b>${esc(d.id)}</b> <span class="rev">mục: ${esc(d.items.map((k) => `${k} (${p.item_kinds[k] || ""})`).join(", "))}${d.based_on.length ? ` · viết dựa trên ${esc(d.based_on.join(", "))}` : ""}</span></summary>
      <div class="rev">Heading bắt buộc: ${esc(d.sections.join(" · "))}</div>
      <textarea data-pk-template="${esc(d.id)}" rows="16" ${ro}>${esc(d.template)}</textarea></details>`).join("");
  const instr = Object.entries(p.instructions).map(([k, text]) => `<details class="pack-part"><summary><b>${esc(k)}</b> <span class="rev">hướng dẫn cho AI</span></summary>
      <textarea data-pk-instr="${esc(k)}" rows="12" ${ro}>${esc(text)}</textarea></details>`).join("");
  const reviews = Object.entries(p.reviews).map(([k, r]) => `<details class="pack-part"><summary><b>${esc(k)}</b> <span class="rev">soát ${esc(r.doc)} ở gate ${esc(r.at.join(", "))}</span></summary>
      <div class="rev">Mỗi dòng một tiêu chí</div><textarea data-pk-review="${esc(k)}" rows="6" ${ro}>${esc(r.rubric.join("\n"))}</textarea></details>`).join("");
  box.innerHTML = `<h3>Nội dung bộ chuẩn <code>${esc(p.name)}</code>${p.extends ? ` <span class="rev">kế thừa ${esc(p.extends)}</span>` : ""}</h3>
    ${p.editable ? `<p class="rev">Sửa rồi bấm Lưu: chỉ phần khác với bộ chuẩn gốc được ghi. Có hiệu lực ở lần kiểm kế tiếp.</p>`
      : `<div class="form"><span class="rev">Bộ chuẩn có sẵn không sửa trực tiếp. Tạo bản riêng (kế thừa nó) để sửa, dùng cho lớp đang chọn:</span>
        <label>Tên<input data-pk-new placeholder="vd. pay-team" size="16"></label><button class="btn primary" data-pk-create="${esc(p.name)}" data-scope="${esc(scope)}">Tạo bản riêng</button></div>`}
    <h4>Mẫu tài liệu</h4>${docs}
    <h4>Hướng dẫn AI viết tài liệu</h4>${instr}
    <h4>Tiêu chí AI soát chất lượng</h4>${reviews || `<div class="rev">không có</div>`}
    ${p.editable ? `<details class="pack-part"><summary><b>pack.yaml</b> <span class="rev">nâng cao: luật, luồng, gate, cú pháp</span></summary><textarea data-pk-yaml rows="24">${esc(p.yaml)}</textarea></details>
      <div class="opts"><button class="btn primary" data-pk-save="${esc(p.name)}">Lưu nội dung bộ chuẩn</button></div>` : ""}`;
  box.dataset.own = JSON.stringify(own || {});
}

function connectionBody(form) {
  const body = { use: form.dataset.use, config: {}, secret: {} };
  for (const el of form.querySelectorAll("[data-c]")) body[el.dataset.c] = el.type === "checkbox" ? el.checked : el.value.trim();
  for (const el of form.querySelectorAll("[data-cfg]")) {
    const kind = el.dataset.kind;
    const raw = el.type === "checkbox" ? el.checked : el.value.trim();
    if (raw === "" && kind !== "bool") continue;
    body.config[el.dataset.cfg] = kind === "list" ? raw.split(",").map((x) => x.trim()).filter(Boolean) : kind === "num" ? Number(raw) : kind === "json" ? JSON.parse(raw) : raw;
  }
  for (const el of form.querySelectorAll("[data-sec]")) if (el.value) body.secret[el.dataset.sec] = el.value;
  const paste = form.querySelector("[data-mcp-paste]");
  if (paste) {
    // the pasted server; the server side moves any token in it to the secret store
    body.config.server = parseMcpPaste(paste.value);
    if (form.dataset.allowed) body.config.allowed_tools = JSON.parse(form.dataset.allowed);
    else body.config.allowed_tools = ["get_*", "list_*", "search_*", "read_*", "find_*"]; // a new server: read-only tools run unattended
  }
  if (!Object.keys(body.secret).length) delete body.secret;
  return body;
}

async function repoSearch(q) {
  const box = $("[data-repo-hits]");
  if (!box) return;
  if (!q.trim()) { box.innerHTML = ""; return; }
  const hits = await api(`/api/docs-repo/search?q=${encodeURIComponent(q)}`);
  box.innerHTML = hits.map((h) => `<li><button class="link" data-repo-file="${esc(h.path)}" data-repo-heading="${esc((h.heading || "").split(" › ").pop())}">${esc(h.path)}:${h.line}</button>
    <span class="rev">${esc(h.heading)}</span><div>${esc(h.snippet).replace(/«/g, "<mark>").replace(/»/g, "</mark>")}</div></li>`).join("") || `<li class="empty">Không có gì khớp.</li>`;
}

async function pageKb() {
  const [items, repo, memories] = await Promise.all([api("/api/kb"), api("/api/docs-repo").catch(() => ({ enabled: false })), api("/api/memories")]);
  const files = Object.entries(repo.files || {}).map(([k, n]) => `${n} ${k}`).join(", ");
  const repoBox = repo.enabled ? `<div class="form repo"><b>Kho tài liệu</b> <span class="rev">${esc(repo.path)} · ${esc(repo.branch)}${repo.remote ? ` → ${esc(repo.remote)}` : ""} · ${esc(files || "trống")}
      ${repo.head ? ` · ${esc(repo.head)}` : ""}${repo.uncommitted ? " · có thay đổi chưa commit" : ""}</span>${repo.error ? `<span class="chip bad">${esc(repo.error)}</span>` : ""}
      <button class="btn small" data-repo-sync>${icon("arrow-path")} Đồng bộ</button>
      <label class="grow">Tìm trong mọi tài liệu<input data-repo-q placeholder="ví dụ: hạn mức hoàn tiền, AO-12/REQ-2"></label></div><ul class="repo-hits" data-repo-hits></ul>`
    : `<div class="rev">Kho tài liệu git chưa bật: đặt <code>docs_repo: docs</code> trong config.yaml để mọi tài liệu thành file Markdown trong một repo git (grep, sửa, review được).</div>`;
  sheet("Kiến thức", repoBox + `<table class="list"><tr><th>#</th><th>Loại</th><th>Tiêu đề · nội dung</th><th>Trạng thái</th><th></th></tr>
    ${items.map((i) => `<tr><td>${i.id}</td><td>${esc(i.kind)}</td><td><b>${esc(i.title)}</b><div>${esc(i.content)}</div>${i.sources.length ? `<div class="chip">${esc(i.sources.join("; "))}</div>` : ""}</td><td>${esc(i.status)}</td>
      <td>${i.status !== "verified" ? `<button class="btn small good" data-kb="${i.id}" data-kb-status="verified">Đúng</button>` : ""}${i.status !== "rejected" ? `<button class="btn small bad" data-kb="${i.id}" data-kb-status="rejected">Sai</button>` : ""}</td></tr>`).join("")}</table>` + memoriesHtml(memories));
}

// The memories that go into prompts (AO-105): a wrong or stale one is dropped here instead of in the database.
function memoriesHtml(memories) {
  const rows = memories.map((m) => `<tr data-memory="${m.id}"><td>${m.id}</td><td>${esc(m.kind)}</td><td>${esc(m.content)}</td>
      <td>${esc(m.scope)}${m.owner ? ` · ${esc(m.owner)}` : ""}</td><td>${esc(m.ticket_key || "")}</td><td>${esc((m.created_at || "").slice(0, 10))}</td>
      <td><button class="btn small bad" data-memory-forget="${m.id}">${icon("x-mark")} Bỏ</button></td></tr>`).join("");
  return `<h3>Memory</h3>` + (rows ? `<table class="list" data-memories><tr><th>#</th><th>Loại</th><th>Nội dung</th><th>Phạm vi</th><th>Ticket nguồn</th><th>Ngày</th><th></th></tr>${rows}</table>`
    : `<div class="empty">Chưa có memory nào.</div>`);
}

// The office's own Claude sign-in (AO-98 token, AO-101 API key) lives on Kết nối › Model AI; Settings only links there.
function claudeLinkHtml(c) {
  const saved = c.claude_api_key?.configured ? "API key" : c.claude_token?.configured ? "token" : "";
  return `<div class="rule" data-claude-link><div class="h"><b>Claude: đăng nhập riêng cho office</b><span class="chip ${saved ? "working" : ""}">${saved ? `${icon("check")} Đã nhập ${saved}` : "Chưa nhập"}</span></div>
      <div class="b">Token gói Claude và API key Anthropic nhập ở Kết nối › Model AI, thẻ Claude.</div>
      <div class="form"><button class="btn" data-claude-open>${icon("link")} Mở thẻ Claude</button></div></div>`;
}

// The Jira project and Confluence space the AI uses, shown in Settings. The office keeps one
// team record behind the scenes (where these settings live); people never see or manage teams.
function aiSourcesHtml(team, ai) {
  if (!team) return "";
  return `<div class="rule" data-team-form="${esc(team.id)}"><div class="h"><b>Jira, Confluence và model của team</b></div>
    <div class="b">Jira project: issue gắn nhãn «ai» trong project này thành việc. Confluence space: nơi AI tìm tài liệu. MCP server cắm thêm cho AI nằm ở Kết nối.
      Model của team: dùng cho ticket của team khi ticket không tự chọn model.</div>
    <div class="form"><label>Jira project<input data-t="jira_project_key" value="${esc(team.jira_project_key || "")}" placeholder="vd. PAY"></label>
      <label>Confluence space<input data-t="confluence_space" value="${esc(team.confluence_space || "")}" placeholder="vd. ARCH"></label>
      <label>Model của team${modelField(`<select data-t="model">${modelOptions(ai, team.settings?.model || "", `Theo Cài đặt › AI (${ai.model})`)}</select>`)}</label>
      <button class="btn" data-team-save="${esc(team.id)}">Lưu</button>
</div></div>`;
}

const EFFORT_VI = { "": "Mặc định của model", low: "low · nhanh, ít suy nghĩ", medium: "medium", high: "high · suy nghĩ kỹ", xhigh: "xhigh", max: "max · tối đa, tốn nhất" };

// Settings › AI with the list every model picker offers: Claude, Kiro and each model provider's models (AO-72).
async function aiSetup() {
  const [setup, adapters] = await Promise.all([api("/api/setup"), api("/api/connections")]);
  state.modelCatalog = modelCatalog(setup.ai, adapters);
  setup.ai.catalog = state.modelCatalog;
  return setup;
}

// The model <option>s of Settings › AI, the new-task form, a ticket's Model sheet and the team form (one list, AO-10,
// AO-72), grouped by provider. `follow` labels a first "" option (no choice).
function modelOptions(ai, current, follow) {
  return catalogOptions(ai.catalog || modelCatalog(ai, []), current, follow);
}

// A model <select> with the button that opens the picker's panel (every model with its facts, a search box) on its
// row: a grid cell of .form would put the button under the box (AO-103 AC-1).
const browseButton = () => `<button type="button" class="icon-btn" data-model-browse aria-label="Xem model theo nhà cung cấp" title="Xem model theo nhà cung cấp">${icon("magnifying-glass")}</button>`;
const modelField = (select) => `<span class="model-field">${select}${browseButton()}</span>`;

let browsing = null;  // the <select> the open picker panel fills

function closeModelBrowser() {
  $("#model-browser")?.remove();
  browsing = null;
}

function openModelBrowser(button) {
  closeModelBrowser();
  const row = button.closest("tr");
  browsing = button.closest(".model-field")?.querySelector("select");
  if (!browsing) return;
  const inner = `<div class="model-browser-head"><input type="search" data-model-q placeholder="Tìm model theo tên hoặc id" aria-label="Tìm model">
      <button type="button" class="btn small" data-kiro-reload title="Hỏi kiro-cli các model tài khoản này dùng được">${icon("arrow-path")} Tải lại model Kiro</button>
      <button type="button" class="icon-btn" data-model-close aria-label="Đóng">${icon("x-mark")}</button></div>
    <div class="error" data-kiro-error hidden></div>
    <div data-model-list>${catalogList(state.modelCatalog || [], browsing.value)}</div>`;
  const html = row ? `<tr id="model-browser"><td colspan="${row.children.length}"><div class="model-browser" role="dialog" aria-label="Chọn model">${inner}</div></td></tr>`
    : `<div id="model-browser" class="model-browser wide" role="dialog" aria-label="Chọn model">${inner}</div>`;
  (row || button.closest("label")).insertAdjacentHTML("afterend", html);
  $("[data-model-q]")?.focus();
}

function filterModelBrowser(query) {
  const list = $("#model-browser [data-model-list]");
  if (list) list.innerHTML = catalogList(filterCatalog(state.modelCatalog || [], query), browsing?.value) + kiroIdRow(state.modelCatalog || [], query);
}

// "Tải lại model Kiro" in the open picker: the list and every model <select> of the page take Kiro's models again;
// what people chose and did not save yet stays chosen.
async function reloadKiroModels() {
  const error = $("#model-browser [data-kiro-error]");
  error.hidden = true;
  try {
    await api("/api/setup/ai/kiro-models", { method: "POST" });
    await aiSetup();
  } catch (err) {
    error.textContent = `Không lấy được model Kiro: ${plainError(err.message)}`;
    error.hidden = false;
    return;
  }
  for (const select of document.querySelectorAll(".model-field select")) {
    const follow = select.querySelector('option[value=""]')?.textContent;
    select.innerHTML = catalogOptions(state.modelCatalog, select.value, follow);
  }
  filterModelBrowser($("[data-model-q]")?.value || "");
}

function pickModel(value) {
  if (browsing) {
    if (![...browsing.options].some((o) => o.value === value)) browsing.add(new Option(value, value), 0);  // a Kiro id typed in the search
    browsing.value = value;
    browsing.dispatchEvent(new Event("change", { bubbles: true }));
  }
  closeModelBrowser();
}

// Kết nối › Model AI, opened at one provider when `id` is given (the picker's "Kết nối", Settings › AI's link).
async function openModelProviders(id = null) {
  closeModelBrowser();
  Object.assign(connUi, { tab: "all", open: PROVIDER_USE, adding: false, focus: id });
  await pageConnections();
}

// The effort <option>s for `model`; the first, "", is `empty` (the model's default, or the next level's choice).
function effortOptions(ai, model, current, empty) {
  const efforts = (model || "").startsWith("kiro") && (ai.kiro?.efforts || []).length ? ai.kiro.efforts.map((e) => e.value) : ai.efforts || [];
  return [["", empty], ...efforts.map((e) => [e, EFFORT_VI[e] || e])].map(([v, l]) => `<option value="${esc(v)}" ${v === (current || "") ? "selected" : ""}>${esc(l)}</option>`).join("");
}

// The ticket's Model button: what it sets for itself (a stage's own choice adds "+N bước").
function modelChip(modelsJson) {
  let own = {};
  try { own = JSON.parse(modelsJson || "{}"); } catch { own = {}; }
  const stages = Object.keys(own.stages || {}).length;
  const label = own.model ? `Model: ${own.model}${own.effort ? ` · ${own.effort}` : ""}` : "Model";
  return stages ? `${label} +${stages} bước` : label;
}

// Model and effort of the office AI and the model that learns after a ticket. With the stage models below they are one
// block of Settings with one "Lưu" (AO-103); `data-was` holds what is saved, so the button knows what changed.
function aiForm(ai) {
  const learn = ai.learn_model || "haiku";
  return `<div class="form">
      <label>Model${modelField(`<select data-ai="model" data-was="${esc(ai.model)}">${modelOptions(ai, ai.model)}</select>`)}</label>
      <label>Effort<select data-ai="effort" data-was="${esc(ai.effort || "")}">${effortOptions(ai, ai.model, ai.effort, EFFORT_VI[""])}</select></label>
      <label title="Run nền sau khi ticket xong, đề xuất skill / memory / KB nháp">Model học sau ticket${modelField(`<select data-learn-model data-was="${esc(learn)}">${modelOptions(ai, learn)}</select>`)}</label>
    </div>
    <p><button type="button" class="link" data-model-providers>${icon("link")} Quản lý nhà cung cấp model (Kết nối › Model AI)</button></p>
    <p class="hint">Kiro tính phí theo credit: số credit mỗi lượt hiện cạnh số token. Effort chỉ áp khi model hỗ trợ mức đó; mức không hỗ trợ thì giữ mặc định.${ai.kiro?.model ? ` Phiên Kiro gần nhất chạy model <code>${esc(ai.kiro.model)}</code>.` : ""}</p>`;
}

const STAGE_MODEL_TITLES = { reviewer: "Reviewer (review code, đối chiếu tài liệu)", close: "Bước Đóng", pr: "Bước Pull request" };

// The office's model of some stages (AO-77): under the ticket's own choice, over the team and the model above.
// "Theo Cài đặt › AI" clears it. Saved by the block's one "Lưu".
function stageModelsForm(ai) {
  const row = ([stage, model]) => `<tr><td title="${esc(stage)}">${esc(STAGE_MODEL_TITLES[stage] || stage)}</td>
      <td>${modelField(`<select data-stage-model="${esc(stage)}" data-was="${esc(model || "")}" aria-label="Model · ${esc(STAGE_MODEL_TITLES[stage] || stage)}">${modelOptions(ai, model || "", `Theo Cài đặt › AI (${ai.model})`)}</select>`)}</td></tr>`;
  return `<h4>Model theo stage</h4>
    <table class="list" data-stage-models>${Object.entries(ai.stage_models || {}).map(row).join("")}</table>
    <p class="hint">Ticket chọn model riêng thì theo ticket. Model của nhà cung cấp hay CLI đặt ở đây luôn áp; model Claude ở đây chỉ áp khi model ở trên cũng là Claude.
      Gợi ý tiết kiệm: model mạnh cho build (ở trên), model rẻ có tool calling cho reviewer, close và pr.</p>`;
}

// The AI block of Settings: what changed since it was drawn or saved.
function aiChanges(block) {
  const changed = (el) => el && el.value !== el.dataset.was;
  const stages = [...block.querySelectorAll("[data-stage-model]")].filter(changed);
  return {
    ai: changed($('[data-ai="model"]', block)) || changed($('[data-ai="effort"]', block)),
    learn: changed($("[data-learn-model]", block)),
    stages: Object.fromEntries(stages.map((el) => [el.dataset.stageModel, el.value])),
  };
}

function aiDirty(block) {
  const c = aiChanges(block);
  return c.ai || c.learn || Object.keys(c.stages).length > 0;
}

// The block's "Lưu": on only while something differs from what is saved; "Đã lưu" once saved.
function syncAiSave(block) {
  const dirty = aiDirty(block);
  $("[data-save-ai]", block).disabled = !dirty;
  if (dirty) $("[data-ai-saved]", block).textContent = "";
}

// Sends each changed part to its endpoint in turn. A part that fails stops the rest and leaves "Lưu" on; the parts
// already sent stay saved (they are independent settings).
async function saveAiBlock(block) {
  const status = $("[data-ai-saved]", block);
  const c = aiChanges(block);
  const sent = (selector) => { for (const el of block.querySelectorAll(selector)) el.dataset.was = el.value; };
  status.textContent = "";
  status.classList.remove("bad");
  try {
    if (c.ai) {
      await api("/api/setup/ai", { method: "POST", body: { model: $('[data-ai="model"]', block).value, effort: $('[data-ai="effort"]', block).value } });
      sent('[data-ai="model"], [data-ai="effort"]');
    }
    if (c.learn) {
      await api("/api/setup/learn", { method: "POST", body: { model: $("[data-learn-model]", block).value } });
      sent("[data-learn-model]");
    }
    if (Object.keys(c.stages).length) {
      await api("/api/setup/stage-models", { method: "POST", body: { stage_models: c.stages } });
      sent("[data-stage-model]");
    }
  } catch (err) {
    syncAiSave(block);
    status.textContent = `Chưa lưu xong: ${plainError(err.message)}`;
    status.classList.add("bad");
    return;
  }
  syncAiSave(block);
  status.textContent = "Đã lưu";
}

async function pageSetup() {
  const [s, teamList, self, restart] = await Promise.all([aiSetup(), api("/api/team"), api("/api/self-improve"), api("/api/restart")]);
  state.restart = restart;
  const restartButton = restartView(restart).button;
  const c = s.connections;
  const integrations = s.integrations || [];  // outside systems in use, from the connections
  const status = (ok, text) => `<span class="chip ${ok ? "working" : ""}">${ok ? icon("check") + " " : ""}${esc(text)}</span>`;
  const projectOpts = {};
  // connections that read code: the code host a project's repository is on
  const codeConns = (await api("/api/connections")).filter((a) => (a.capabilities || []).includes("code_read")).flatMap((a) => (a.connections || []).filter((x) => x.enabled).map((x) => [x.id, `${x.id} (${a.title || a.name})`]));
  projectOpts.conn = (sel) => `<option value="">— không gắn —</option>${codeConns.concat(sel && !codeConns.some(([v]) => v === sel) ? [[sel, `${sel} (không còn)`]] : []).map(([v, l]) => `<option value="${esc(v)}" ${v === sel ? "selected" : ""}>${esc(l)}</option>`).join("")}`;
  sheet("Cài đặt", `
    <h3>AI</h3>
    <div class="ai-block" data-ai-block>
      ${aiForm(s.ai)}
      ${stageModelsForm(s.ai)}
      <div class="ai-save"><button class="btn primary" data-save-ai disabled>Lưu</button><span class="saved" data-ai-saved role="status"></span></div>
    </div>

    <h3>Kiểm tra</h3>
    <div class="form"><label>Test chạy ở mỗi vòng kiểm tra<select data-test-scope>
        <option value="touched" ${s.tests?.scope === "touched" ? "selected" : ""}>Chỉ file test mới hoặc đã sửa của nhánh</option>
        <option value="changed" ${s.tests?.scope === "changed" ? "selected" : ""}>Test liên quan tới thay đổi</option>
        <option value="all" ${s.tests?.scope === "all" ? "selected" : ""}>Toàn bộ test</option></select></label>
      <label class="check"><input type="checkbox" data-test-check="tests_catch_change" ${s.tests?.tests_catch_change ? "checked" : ""}> Check mutant (tests_catch_change): đặt code đã sửa về bản gốc rồi chạy lại test, test phải đỏ</label>
      <label class="check"><input type="checkbox" data-test-check="flaky_rerun" ${s.tests?.flaky_rerun ? "checked" : ""}> Check flaky (flaky_rerun): chạy lại test ở bước PR để xem kết quả có ổn định không</label>
      <label class="check"><input type="checkbox" data-test-check="merge_test" ${s.tests?.merge_test ? "checked" : ""}> Chạy toàn bộ test trên kết quả merge trước khi đưa vào nhánh chính (tắt: merge xong ngay, không test lại)</label>
      <label class="check"><input type="checkbox" data-test-check="merge_gate" ${s.tests?.merge_gate ? "checked" : ""}> Chốt nhanh khi không chạy toàn bộ test lúc merge: chạy các file test dưới đây và file test nhánh thêm/sửa trên kết quả merge; đỏ thì không merge, AI được gọi sửa</label>
      <label>File test của chốt nhanh (mỗi dòng một file, tính từ gốc repo; file repo không có thì bỏ qua)<textarea rows="3" data-gate-tests>${esc((s.tests?.merge_gate_tests || []).join("\n"))}</textarea></label>
      <label>Trần thời gian của chốt nhanh (giây; quá trần chỉ cảnh báo, 0 = không cảnh báo)<input type="number" min="0" step="1" data-gate-cap value="${esc(s.tests?.merge_gate_cap_s ?? 30)}"></label>
      <label>Số vòng sửa check tối đa trước khi gọi người (0 = không giới hạn)<input type="number" min="0" step="1" data-round-limit value="${esc(s.tests?.round_limit ?? 3)}"></label>
      <label>Trần chi phí mỗi ticket (USD, 0 = không giới hạn)<input type="number" min="0" step="0.5" data-budget="ticket_usd" value="${Number(s.budget?.ticket_usd || 0)}"></label>
      <label>Trần chi phí mỗi lượt stage (USD, 0 = không giới hạn)<input type="number" min="0" step="0.5" data-budget="stage_usd" value="${Number(s.budget?.stage_usd || 0)}"></label>
      <p class="hint">Tới 50% và 80% office nhắc trong ticket và chat; tới 100% ticket tạm dừng cho tới khi có người nâng trần.</p></div>
    <p class="hint">Ba lựa chọn này là mặc định chung. Từng ticket đổi riêng được bằng nút "Kiểm tra" trên ticket.</p>
    <p class="hint">Bật (mặc định): mỗi vòng kiểm tra, office chỉ chạy các file test bị sửa và các file test có nhắc tới file code bị sửa, nên nhanh hơn nhiều. Office vẫn chạy toàn bộ khi thay đổi đụng file mà mọi test phụ thuộc (conftest.py, pyproject.toml, package.json…), khi không tìm ra test liên quan, và một lần lúc merge.
      Tắt: chạy toàn bộ test ở mọi vòng. Project dùng lệnh test không nhận danh sách file thì khai thêm <code>test_changed</code> có <code>{tests}</code> trong profile.</p>

    <h3>Khởi động lại</h3>
    <div class="form">
      <button class="btn primary" data-restart-cmd="graceful" ${restartButton.disabled ? "disabled" : ""}>Khởi động lại khi rảnh</button>
      <label>Chờ tối đa (phút) rồi hỏi chờ tiếp hay cắt luôn<input type="number" min="1" step="1" data-restart-wait value="${esc(restart.wait_min)}"></label>
    </div>
    ${restartButton.hint ? `<p class="hint">${esc(restartButton.hint)}</p>` : ""}
    <p class="hint">Không nhận lượt ticket mới (chat vẫn trả lời), chờ các lượt đang chạy xong rồi khởi động lại để nạp code mới. Từ dòng lệnh: <code>minions restart --graceful</code>.</p>

    <h3 data-setup-projects>Repo / dự án</h3>
    <p class="hint">Thư mục repo trên máy này (để trống nếu repo chỉ nằm trên code host: office đọc qua kết nối). AI làm trên git worktree riêng cho mỗi việc, không sửa thẳng nhánh của bạn. Lệnh test/build để AI tự kiểm tra (để trống nếu chưa có).</p>
    ${s.projects.map((p) => projectForm(p, projectOpts)).join("")}
    ${projectForm({ id: "", name: "", path: "", team_id: "", repo_url: "", code_connection: "", main_branch: "", test: "", build: "", lint: "", ui_seed: "", ui_start: "", ui_url: "", ui_paths: "" }, projectOpts)}

    <h3>Kết nối</h3>
    <p class="hint">Token được lưu trên máy chủ (thư mục secrets), không hiện lại và AI không bao giờ thấy.</p>
    <div class="rule"><div class="h"><b>Telegram</b>${status(c.telegram.running, c.telegram.running ? `@${c.telegram.bot} · ${c.telegram.bound ? "đã nối group" : "chờ /start trong group"}` : c.telegram.configured ? "có token, chưa chạy" : "chưa kết nối")}</div>
      <div class="b">@BotFather → /newbot → dán token. Sau đó tạo group, bật Topics, thêm bot làm admin và nhắn /start trong group.
Đổi sang bot khác: dán token mới rồi bấm Kết nối, bot cũ dừng ngay. Nếu bot mới được thêm vào group cũ thì các topic cũ dùng tiếp.</div>
      ${c.telegram.env_override ? `<div class="b">${icon("exclamation-triangle", "warn")} Biến môi trường ${esc(c.telegram.env_override)} đang chứa token và được ưu tiên khi khởi động. Hãy xoá biến này nếu muốn dùng token nhập ở đây.</div>` : ""}
      <div class="form"><label>Bot token${c.telegram.running ? " mới" : ""}<input data-c="tg_token" type="password" placeholder="123456789:AA…"></label><button class="btn primary" data-save-telegram>${c.telegram.running ? "Đổi bot" : "Kết nối"}</button>
        ${c.telegram.running && c.telegram.bound ? `<button class="btn" data-telegram-unbind>Chuyển sang group mới</button>` : ""}
        ${c.telegram.configured ? `<button class="btn bad" data-telegram-off>Tắt Telegram</button>` : ""}</div></div>
    ${claudeLinkHtml(c)}
    <div class="rule"><div class="h"><b>Jira, Confluence, Bitbucket, GitHub, MCP…</b>${status(integrations.length > 0, integrations.length ? `${integrations.length} hệ thống đã nối` : "chưa nối hệ thống nào")}</div>
      <div class="b">${integrations.length ? integrations.map((a) => `${esc(a.title)}: ${a.connections.map((x) => `${esc(x.id)} (${x.enabled ? (HEALTH[x.state] || HEALTH.unconfigured)[1] : "đang tắt"}, ${x.write ? "được ghi" : "chỉ đọc"})`).join(", ")}`).join("\n")
        : "Mọi hệ thống bên ngoài (Jira, Confluence, Bitbucket Cloud hoặc Server / Data Center, GitHub…; cơ sở dữ liệu qua MCP) được nối ở trang Kết nối. Không có cũng được: AI làm trên máy này và nhờ người tạo PR."}</div>
      <div class="form"><button class="btn primary" data-page="connections">Mở Kết nối</button></div></div>
    ${aiSourcesHtml(teamList.teams[0], s.ai)}
    ${selfImproveHtml(self)}`);
}

// The office improving its own code: on / off lives in config.yaml (self_improve), this shows what it is doing.
const SELF_STATE = { open: "đang làm", merged: "đã merge, chờ restart", restarting: "đang restart", live: "đã chạy bản mới",
  rolled_back: "quay lui, đã dừng", skipped: "không có gì để sửa", closed: "xong" };
function selfImproveHtml(v) {
  const ok = v.enabled && !v.problems.length;
  const cfg = v.config || {};
  return `<h3>Tự cải tiến</h3>
    <div class="rule"><div class="h"><b>AI tự soi lại các run và sửa code của chính nó</b><span class="chip ${ok ? "working" : ""}">${ok ? icon("check") + " đang bật" : v.enabled ? "chưa chạy được" : "đang tắt"}</span></div>
      <div class="b">Project: ${esc(v.project || "chưa có")} · ${v.supervised ? "chạy dưới minions supervise: tự restart, bản lỗi tự quay lui" : "không chạy dưới minions supervise: merge xong phải tự restart"}
Soi lại: ${cfg.review_every_h ? `mỗi ${cfg.review_every_h} giờ` : "không theo lịch"}${cfg.on_failure ? ", khi run lỗi" : ""} · tối đa ${cfg.max_open} việc cùng lúc, ${cfg.max_per_day} việc / ngày
${v.holding ? `${icon("pause")} Đang chờ các run chạy xong để ${esc(v.holding)}
` : ""}${v.problems.map((x) => `${icon("exclamation-triangle", "warn")} ${esc(x)}`).join("\n")}</div>
      ${v.tickets.length ? `<ul class="self-list">${v.tickets.map((t) => `<li><button class="link" data-open="${esc(t.ticket)}">${esc(t.ticket)}</button> ${esc(SELF_STATE[t.state] || t.state)}${t.after ? ` · ${esc(t.after)}` : ""} <span class="rev">${esc(t.reason)}</span></li>`).join("")}</ul>` : ""}
      <div class="form"><button class="btn" data-self-review ${ok ? "" : "disabled"}>Soi lại ngay</button></div></div>`;
}

const PERM_MODES = [
  ["read_only", "Chỉ đọc", "AI đọc code và chạy lệnh chỉ đọc; mọi thay đổi (sửa file, commit, chạy lệnh khác) đều hỏi."],
  ["workspace", "Tự động trong workspace (khuyên dùng)", "AI tự sửa file, chạy test/build và commit trong nhánh riêng của việc. Chỉ hỏi khi ra mạng (push, curl), đụng thư mục khác, xoá đệ quy hoặc chạy chương trình lạ."],
  ["folder", "Toàn quyền trong thư mục code", "AI làm mọi thứ trong thư mục của việc: chạy mọi lệnh và script, xoá, git reset. Chỉ hỏi khi ra mạng (push, tải gói, curl) hoặc đụng thư mục khác. Không có sandbox: một script tự viết vẫn có thể ghi ra ngoài."],
  ["full", "Tin tưởng hoàn toàn", "Không hỏi gì, trừ các lệnh nguy hiểm luôn bị chặn và các rule. Chỉ dùng với repo thử nghiệm."],
];

// "KEY=VALUE" per line ↔ an object (the build's timeouts and variables in the project form)
function kvLines(map) {
  return Object.entries(map || {}).map(([name, value]) => `${name}=${value}`).join("\n");
}

function kvParse(text) {
  const map = {};
  for (const line of text.split("\n")) {
    const at = line.indexOf("=");
    if (!line.trim()) continue;
    if (at < 1) throw new Error(`Cần dạng TÊN=GIÁ TRỊ, mỗi dòng một cặp: "${line.trim()}"`);
    map[line.slice(0, at).trim()] = line.slice(at + 1).trim();
  }
  return map;
}

function projectForm(p, projectOpts) {
  const k = esc(p.id || "new");
  return `<div class="rule" data-proj="${k}"><div class="h"><b>${p.id ? esc(p.name) : "Thêm repo mới"}</b>${p.path ? `<span class="chip">${esc(p.path)}</span>` : ""}${p.id && p.path ? `<button class="btn small" data-ide-open="project:${esc(p.id)}">${icon("code-bracket")} Mở code</button>` : ""}</div>
    <div class="form">
      <label>Tên<input data-pf="name" value="${esc(p.name)}" placeholder="vd. billing"></label>
      <label>Thư mục repo<input data-pf="path" value="${esc(p.path || "")}" placeholder="vd. F:/code/billing"></label>
      <label>Kết nối code<select data-pf="code_connection" title="Code host chứa repo này: push, pull request và webhook đi qua kết nối này">${projectOpts.conn ? projectOpts.conn(p.code_connection || "") : ""}</select></label>
      <label>Repo trên code host<input data-pf="repo_url" value="${esc(p.repo_url || "")}" placeholder="ICONNECT/tcbs-bond-trading hoặc dán link"></label>
      <label>Nhánh chính<input data-pf="main_branch" value="${esc(p.main_branch || "")}" placeholder="vd. master, develop"></label>
      <label class="check" title="Webhook CI của GitHub hoặc Bitbucket Cloud báo check đỏ trên nhánh chính: office tạo ticket quick kèm log đã lọc; lỗi lặp lại thì thêm comment vào ticket đang mở"><input type="checkbox" data-pf-ci-tickets ${p.ci_tickets ? "checked" : ""}> Tạo ticket khi CI nhánh chính đỏ</label>
      <label>Lệnh test<textarea data-pf="test" rows="1" placeholder="vd. mvn -q test" title="Nhiều lệnh: mỗi dòng một lệnh">${esc(p.test)}</textarea></label>
      <label>Lệnh build<textarea data-pf="build" rows="1" placeholder="vd. mvn -q package -DskipTests" title="Nhiều lệnh: mỗi dòng một lệnh">${esc(p.build)}</textarea></label>
      <label>Lệnh lint<textarea data-pf="lint" rows="1" title="Nhiều lệnh: mỗi dòng một lệnh">${esc(p.lint)}</textarea></label>
      <label>Lệnh sau mỗi lần sửa file<input data-pf="on_edit" value="${esc(p.on_edit || "")}" placeholder="vd. uv run ruff check {file}" title="Chạy sau mỗi lần AI sửa file; {file} là đường dẫn file vừa sửa. Báo lỗi (exit khác 0) quay lại cho AI ngay trong lượt (Claude); Kiro chỉ chạy lệnh và ghi sự kiện. Một lệnh, timeout 20 giây (timeouts: on_edit=...)"></label>
      <label>Chỉ chạy cho file (glob)<input data-pf="on_edit_files" value="${esc((p.on_edit_files || []).join(", "))}" placeholder="vd. src/**/*.py, tests/**/*.py" title="Để trống = mọi file"></label>
      <label>Lệnh setup<textarea data-pf="setup" rows="1" placeholder="vd. npm ci" title="Chạy trước lệnh build (tải thư viện). Nhiều lệnh: mỗi dòng một lệnh">${esc(p.setup || "")}</textarea></label>
      <label>Timeout (giây) từng lệnh<textarea data-pf="timeouts" rows="1" placeholder="vd. test=1800" title="Mỗi dòng: LỆNH=SỐ GIÂY (setup, build, test, lint). Mặc định 900">${esc(kvLines((p.profile || {}).timeouts))}</textarea></label>
      <label>Biến môi trường build (không bí mật)<textarea data-pf="env" rows="1" placeholder="vd. MAVEN_OPTS=-Xmx2g" title="Mỗi dòng: TÊN=GIÁ TRỊ. Token, mật khẩu: đặt trong môi trường của máy hoặc dùng kết nối">${esc(kvLines((p.profile || {}).env))}</textarea></label>
      <label>Giao diện: lệnh seed<input data-pf="ui_seed" value="${esc(p.ui_seed)}" placeholder="vd. uv run python scripts/ui_seed.py" title="Chạy trước lệnh start, nhận AO_UI_PORT, AO_UI_DATA, AO_UI_TOKEN"></label>
      <label>Giao diện: lệnh start<input data-pf="ui_start" value="${esc(p.ui_start)}" placeholder="vd. npm run dev -- --port {port}" title="Chỉ nghe 127.0.0.1; {port} và {data} được thay; token ở biến AO_UI_TOKEN"></label>
      <label>Giao diện: URL<input data-pf="ui_url" value="${esc(p.ui_url)}" placeholder="vd. http://127.0.0.1:{port}/login?t={token}"></label>
      <label>Giao diện: file UI (glob)<input data-pf="ui_paths" value="${esc(p.ui_paths)}" placeholder="vd. src/**/static/**, *.css"></label>
      <div class="row"><button class="btn" data-detect-toolchain="${k}" title="Đọc tên các file ở gốc repo (pyproject.toml, go.mod, Cargo.toml, pom.xml…) và điền lệnh đề xuất của gói toolchain vào các ô đang trống">Nhận diện lệnh</button>
      <button class="btn primary" data-save-project="${k}">${p.id ? "Lưu" : "Thêm"}</button></div>
    </div>
    ${p.id ? `<div class="form perm">
      <label>Quyền của AI<select data-perm-mode="${k}">${PERM_MODES.map(([v, l]) => `<option value="${v}" ${v === (p.permission_mode || "workspace") ? "selected" : ""}>${esc(l)}</option>`).join("")}</select></label>
      <div class="b">${esc((PERM_MODES.find(([v]) => v === (p.permission_mode || "workspace")) || [])[2] || "")}</div>
      <label class="check"><input type="checkbox" data-one-at-a-time="${k}" ${p.runs_one_at_a_time ? "checked" : ""}> Chạy từng ticket một</label>
      <div class="b">Ticket bắt đầu sau chờ ticket trước của dự án xong rồi mới chạy. Tắt thì các ticket đang chờ chạy ngay.</div>
    </div>
    ${(p.allow_rules || []).length ? `<div class="b">Luôn cho phép: ${(p.allow_rules || []).map((r) => `<span class="chip">${esc(r)} <button class="x" data-rule-del="${k}" data-rule="${esc(r)}" title="Bỏ" aria-label="Bỏ">${icon("x-mark")}</button></span>`).join(" ")}</div>` : ""}` : ""}
    </div>`;
}

// ---- events --------------------------------------------------------------------------------------------------

function openTicket(key) {
  if (!state.open.includes(key)) state.open.push(key);
  state.focus = key;
  save();
  renderTabs();
  renderSidebar();
  renderPanes();
  loadPane(key);
}

document.addEventListener("click", (e) => {
  const t = e.target.closest("[data-close], button, a, [data-group], [data-view]");
  if (!t) return;
  const ds = t.dataset;
  if (ds.open) { e.preventDefault(); $("#overlay").hidden = true; openTicket(ds.open); return; }
  if (ds.chatStop !== undefined) return act(async () => { await api("/api/copilot/stop", { method: "POST" }); });
  if (ds.modelBrowse !== undefined) { openModelBrowser(t); return; }
  if (ds.modelClose !== undefined) { closeModelBrowser(); return; }
  if (ds.modelPick) { pickModel(ds.modelPick); return; }
  if (ds.kiroReload !== undefined) return act(reloadKiroModels);
  if (ds.welcomeHide !== undefined) { localStorage.setItem(HIDDEN_KEY, "1"); $("#welcome").innerHTML = ""; return; }
  if (ds.welcomeProject !== undefined) return act(async () => { await pageSetup(); $("[data-setup-projects]")?.scrollIntoView(); });
  if (ds.modelConnect) return act(() => openModelProviders(ds.modelConnect));
  if (ds.modelProviders !== undefined || ds.claudeOpen !== undefined) return act(() => openModelProviders());
  if (ds.ideOpen) { e.preventDefault(); if (!$("#overlay").hidden) closeSheet(); openIde(ds.ideOpen); return; }
  if (ds.srcFile) { e.preventDefault(); return act(() => openSourceFile(ds.srcKey, ds.srcFile, ds.srcLoc)); }
  if (ds.shot) { openLightbox(ds.shot, ds.shotTitle || "Ảnh chụp"); return; }
  if (ds.lightboxClose !== undefined) { closeLightbox(); return; }
  if (ds.closedToggle) {
    const box = closedBox(ds.closedToggle);
    box.open = !box.open;
    if (box.open) return act(() => loadClosed(0, ds.closedToggle));
    renderSidebar();
    return;
  }
  if (ds.scheduledToggle !== undefined) { state.scheduledOpen = !state.scheduledOpen; renderSidebar(); return; }
  if (ds.slots !== undefined) { openSlots(); return; }
  if (ds.closedMore) return act(() => loadClosed(closedBox(ds.closedMore).items.length, ds.closedMore));
  if (ds.backlogStart) return act(async () => {
    await api(`/api/tickets/${encodeURIComponent(ds.backlogStart)}/backlog/start`, { method: "POST" });
    toast(`Đã bắt đầu ${ds.backlogStart}`);
    await loadBoard();
    openTicket(ds.backlogStart);
  });
  if (ds.reopenSend) return act(async () => {
    const stage = $("[data-reopen-stage]").value;
    const text = $("[data-reopen-text]").value.trim();
    if (!text) { toast("Cần lý do mở lại", true); return; }
    await api(`/api/tickets/${ds.reopenSend}/control`, { method: "POST", body: { cmd: "reopen", stage, text } });
    $("#overlay").hidden = true;
    toast(`Đã mở lại ${ds.reopenSend}`);
    await reloadClosed();
    await refresh(ds.reopenSend);
  });
  if (ds.close) {
    e.stopPropagation();
    state.open = state.open.filter((k) => k !== ds.close);
    if (state.focus === ds.close) state.focus = state.open[0] || null;
    forgetAnswered(ds.close);
    save(); renderTabs(); renderPanes();
    return;
  }
  if (ds.tab) { state.focus = ds.tab; save(); renderTabs(); renderSidebar(); renderPanes(); return; }
  if (ds.split !== undefined) { state.split = !state.split; save(); renderTabs(); renderPanes(); return; }
  if (ds.chatHome !== undefined) { if (!$("#overlay").hidden) closeSheet(); state.focus = null; save(); renderTabs(); renderSidebar(); renderPanes(); return; }
  if (ds.chatSend !== undefined) {
    const box = $("[data-chat-input]");
    const text = (box?.value || "").trim();
    if (!text || !state.chat.conv) return;
    return act(async () => {
      const m = await api(`/api/conversations/${state.chat.conv.id}/messages`, { method: "POST", body: { body: text } });
      box.value = "";
      if (!state.chat.messages.some((x) => x.id === m.id)) state.chat.messages.push(m);
      state.chat.thinking = true;
      renderChat();
    });
  }
  if (ds.side) { state.side = state.side === ds.side ? "" : ds.side; save(); renderTabs(); renderSide(); return; }
  if (t.hasAttribute("data-group")) { t.classList.toggle("open"); return; }
  if (ds.view) {
    if (String(getSelection())) return;  // selecting text in a line is not a click on it
    const view = state.views[ds.view];
    if (view?.open) { view.open = false; renderPanes(); return; }
    if (view) view.open = true;
    loadView(ds.view, ds.run, Number(ds.seq));
    renderPanes();
    return;
  }
  if (ds.closeSheet !== undefined) { closeSheet(); return; }
  if (ds.new !== undefined) return act(pageNewTask);
  if (ds.me !== undefined) {  // the name this browser acts as: optional, kept in this browser only
    const name = prompt("Tên của bạn trên trình duyệt này (ghi vào lịch sử khi bạn duyệt, trả lời…). Để trống = Owner (chủ máy).", state.me === "user" ? "" : state.me);
    if (name === null) return;
    state.me = name.trim().replace(/\s+/g, " ").slice(0, 60) || "user";
    if (state.me === "user") localStorage.removeItem("minions.name"); else localStorage.setItem("minions.name", state.me);
    toast(`Thao tác trên trình duyệt này được ghi tên ${meName()}`);
    return act(async () => { await loadBoard(); for (const k of paneKeys()) await loadTicket(k); renderPanes(); });
  }
  if (ds.page) return act({ inbox: pageInbox, metrics: () => loadSheet("Số đo kết quả", () => pageMetrics()), rules: pageRules, kb: pageKb, team: pageSetup, setup: pageSetup, connections: () => loadSheet("Kết nối", pageConnections), standard: () => pageStandard() }[ds.page]);
  if (ds.retry === "board") return act(async () => { if (await firstBoard()) renderPanes(); });
  if (ds.retry === "sheet") return act(() => state.retrySheet?.());
  if (ds.retryTicket) return act(() => loadPane(ds.retryTicket));
  if (t.dataset.ruleDel) return act(async () => {
    const s = await api("/api/setup");
    const proj = s.projects.find((x) => x.id === t.dataset.ruleDel);
    await api(`/api/projects/${t.dataset.ruleDel}/permissions`, { method: "POST", body: { allow_rules: (proj.allow_rules || []).filter((r) => r !== t.dataset.rule) } });
    await pageSetup();
  });
  if (ds.restartCmd) return act(async () => {
    const cmd = ds.restartCmd;
    const call = { graceful: ["/api/restart", "POST", { mode: "graceful" }], now: ["/api/restart", "POST", { mode: "now" }], extend: ["/api/restart/extend", "POST"], cancel: ["/api/restart", "DELETE"] }[cmd];
    state.restart = await api(call[0], { method: call[1], body: call[2] });
    toast({ graceful: "Office sẽ khởi động lại khi các lượt đang chạy xong", now: "Office đang khởi động lại", extend: "Chờ thêm", cancel: "Đã huỷ khởi động lại" }[cmd]);
    renderSidebar();
    if (cmd === "graceful") await pageSetup();
  });
  if (ds.saveAi !== undefined) return act(() => saveAiBlock(t.closest("[data-ai-block]")));
  if (ds.detectToolchain) return act(async () => {
    const box = document.querySelector(`[data-proj="${CSS.escape(ds.detectToolchain)}"]`);
    const path = box?.querySelector('[data-pf="path"]')?.value.trim();
    if (!path) return toast("Nhập thư mục repo trước");
    const r = await api(`/api/setup/toolchain?path=${encodeURIComponent(path)}`);
    if (!r.toolchains.length) return toast("Không nhận ra ngôn ngữ của repo này; thêm gói toolchain trong <data>/toolchains");
    for (const [key, cmds] of Object.entries(r.commands)) {
      const field = box.querySelector(`[data-pf="${key}"]`);
      if (field && !field.value.trim()) field.value = cmds.map(argv => argv.join(" ")).join("\n");
    }
    toast(`Nhận ra: ${r.toolchains.map(t => t.name).join(", ")}. Xem lại lệnh rồi bấm Lưu`);
  });
  if (ds.saveProject) return act(async () => {
    const box = t.closest("[data-proj]");
    const v = (n) => ($(`[data-pf="${n}"]`, box)?.value || "").trim();
    const timeouts = Object.fromEntries(Object.entries(kvParse(v("timeouts"))).map(([name, s]) => [name, Number(s)]));
    if (Object.values(timeouts).some((s) => !Number.isInteger(s) || s <= 0)) throw new Error("Timeout: mỗi dòng LỆNH=SỐ GIÂY, vd. test=1800");
    const build = { setup: v("setup"), timeouts, env: kvParse(v("env")), on_edit: v("on_edit"), on_edit_files: v("on_edit_files").split(/[\s,]+/).filter(Boolean) };
    const ciTickets = Boolean($("[data-pf-ci-tickets]", box)?.checked);
    const r = await api("/api/setup/project", { method: "POST", body: { id: ds.saveProject === "new" ? null : ds.saveProject, name: v("name"), path: v("path"), repo_url: v("repo_url") || null, code_connection: v("code_connection"), main_branch: v("main_branch"), ci_tickets: ciTickets, test: v("test"), build: v("build"), lint: v("lint"), ui_seed: v("ui_seed"), ui_start: v("ui_start"), ui_url: v("ui_url"), ui_paths: v("ui_paths"), ...build } });
    toast(r.imported_rules.length ? `Đã lưu · nhập ${r.imported_rules.length} quy ước từ repo` : "Đã lưu");
    await pageSetup();
    for (const w of r.warnings || []) toast(`Lưu ý: ${w}`, true);
  });
  const conn = (n) => ($(`[data-c="${n}"]`)?.value || "").trim();
  if (ds.saveTelegram !== undefined) return act(async () => { const r = await api("/api/setup/telegram", { method: "POST", body: { token: conn("tg_token") } }); toast(`Đã nối bot @${r.bot}. ${r.next}`); if (r.warning) toast(r.warning, true); await pageSetup(); });
  if (ds.telegramUnbind !== undefined) {
    if (!confirm("Chuyển bot sang group mới? Group hiện tại sẽ nhận tin báo và bot ngừng làm việc ở đó cho tới khi có /start.")) return;
    return act(async () => { const r = await api("/api/setup/telegram/unbind", { method: "POST" }); toast(r.next); await pageSetup(); });
  }
  if (ds.saveClaudeToken !== undefined) {
    const error = $("[data-claude-token-error]");
    if (!conn("claude_token")) {
      error.textContent = "Dán token do lệnh claude setup-token in ra rồi bấm Lưu.";
      error.hidden = false;
      return;
    }
    return act(async () => { await api("/api/setup/claude-token", { method: "POST", body: { token: conn("claude_token") } }); toast("Đã lưu token Claude: áp dụng từ lượt chạy kế tiếp"); await pageConnections(); });
  }
  if (ds.claudeTokenOff !== undefined) {
    if (!confirm("Xoá token Claude của office? Các lượt chạy sau dùng lại đăng nhập Claude của máy (email tài khoản lại vào prompt).")) return;
    return act(async () => { await api("/api/setup/claude-token/off", { method: "POST" }); toast("Đã xoá token Claude"); await pageConnections(); });
  }
  if (ds.saveClaudeApiKey !== undefined) {
    const error = $("[data-claude-api-key-error]");
    return act(async () => {
      try {
        await api("/api/setup/claude-api-key", { method: "POST", body: { api_key: conn("claude_api_key") } });
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        return;
      }
      toast("Đã lưu API key Anthropic: áp dụng từ lượt chạy kế tiếp");
      await pageConnections();
    });
  }
  if (ds.claudeApiKeyOff !== undefined) {
    if (!confirm("Xoá API key Anthropic của office? Các lượt chạy sau dùng token (nếu có) hoặc đăng nhập Claude của máy.")) return;
    return act(async () => { await api("/api/setup/claude-api-key/off", { method: "POST" }); toast("Đã xoá API key Anthropic"); await pageConnections(); });
  }
  if (ds.templateAdd) {
    const form = t.closest("[data-template]");
    const error = form.querySelector("[data-template-error]");
    const template = (state.modelTemplates || []).find((x) => x.id === ds.templateAdd);
    let body;
    try {
      body = templateBody(template, form.querySelector("[data-template-key]").value, form.querySelector("[data-template-url]").value);
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      return;
    }
    return act(async () => { await api("/api/connections", { method: "POST", body }); toast(`Đã thêm ${template.name}: model của nó có trong mọi bộ chọn model`); await openModelProviders(body.id); });
  }
  if (ds.localAdd) {
    const suggestion = (state.localModels || []).find((x) => x.id === ds.localAdd);
    return act(async () => { await api("/api/connections", { method: "POST", body: localBody(suggestion) }); toast(`Đã thêm ${suggestion.name}`); await openModelProviders(suggestion.id); });
  }
  if (ds.cliCheck) return act(async () => {
    const [cli] = await api(`/api/setup/clis?prefix=${encodeURIComponent(ds.cliCheck)}`);
    t.closest("[data-cli]").outerHTML = cliCard(cli);
  });
  if (ds.catalogUpdate !== undefined) {
    const error = $("[data-catalog-error]");
    return act(async () => {
      try {
        await api("/api/model-catalog/update", { method: "POST" });
      } catch (err) {
        // AC-3: the catalog in use stays; the page says why
        error.textContent = `Không cập nhật được danh mục: ${err.message}. Danh mục cũ vẫn dùng.`;
        error.hidden = false;
        return;
      }
      toast("Đã cập nhật danh mục model từ models.dev");
      await pageConnections();
    });
  }
  if (ds.telegramOff !== undefined) return act(async () => { const r = await api("/api/setup/telegram/off", { method: "POST" }); toast("Đã tắt Telegram"); if (r.warning) toast(r.warning, true); await pageSetup(); });
  const pane = t.closest("[data-pane]");
  const key = pane?.dataset.pane;
  if (ds.merge && key) {
    if (!confirm(`Merge nhánh của ${key} vào ${ds.merge}? Office chạy test trên kết quả merge; test lỗi hoặc xung đột thì ${ds.merge} giữ nguyên.`)) return;
    return act(async () => { await api(`/api/tickets/${key}/merge/start`, { method: "POST" }); toast("Đang merge, kết quả sẽ hiện ở timeline"); await refresh(key); });
  }
  if (ds.docTab !== undefined) { state.docTab[ds.docKey] = ds.docTab; return renderSide(); }
  if (ds.reopen !== undefined && key) { pageReopen(key); return; }
  if (ds.ticketChecks !== undefined && key) return act(() => pageTicketChecks(key));
  if (ds.saveTicketChecks !== undefined) return act(async () => {
    const pick = (n) => $(`[data-tc="${n}"]`).value;
    const flag = (n) => (pick(n) === "" ? null : pick(n) === "on");
    const roundLimit = pick("round_limit").trim() === "" ? null : Number(pick("round_limit"));
    await api(`/api/tickets/${ds.saveTicketChecks}/checks`, { method: "POST", body: { test_scope: pick("test_scope") || null, repo_test: flag("repo:test"), tests_catch_change: flag("tests_catch_change"), flaky_rerun: flag("flaky_rerun"), merge_test: flag("merge_test"), merge_gate: flag("merge_gate"), round_limit: roundLimit, cost_cap_usd: pick("cost_cap_usd") === "" ? null : Math.max(0, Number(pick("cost_cap_usd")) || 0) } });
    $("#overlay").hidden = true;
    toast("Đã lưu; áp dụng từ vòng kiểm tra kế tiếp của ticket");
    await refresh(ds.saveTicketChecks);
  });
  if (ds.ticketModels !== undefined && key) return act(() => pageTicketModels(key));
  if (ds.saveTicketModel !== undefined) return act(async () => {
    const stage = ds.stage;
    const pick = (kind) => $(`[data-tm-${kind}="${stage}"]`).value;
    await api(`/api/tickets/${ds.saveTicketModel}/models`, { method: "POST", body: { stage: stage || null, model: pick("model"), effort: pick("effort") } });
    toast("Đã lưu; áp dụng từ lượt sau của ticket");
    await refresh(ds.saveTicketModel);
    await pageTicketModels(ds.saveTicketModel);
  });
  if (ds.openTicket) return openTicket(ds.openTicket);
  if (ds.stdSave !== undefined || ds.stdClear !== undefined) return act(async () => {
    const form = document.querySelector("[data-std-form]");
    const body = { scope: form.dataset.scope, pack: null, rules: {} };
    if (ds.stdSave !== undefined) {
      body.pack = form.querySelector("[data-std-pack]").value || null;
      for (const el of form.querySelectorAll("[data-std-rule]")) if (el.value) body.rules[el.dataset.stdRule] = el.value;
    }
    await api("/api/doc-profile", { method: "PUT", body });
    toast(ds.stdSave !== undefined ? "Đã lưu chuẩn tài liệu" : "Đã bỏ lớp này");
    await pageStandard(form.dataset.scope);
  });
  if (ds.std) return act(() => pageStandard(ds.std));
  if (ds.connTab) return act(async () => { connUi.tab = ds.connTab; await pageConnections(); });
  if (ds.connOpen) return act(async () => { Object.assign(connUi, { open: connUi.open === ds.connOpen ? null : ds.connOpen, adding: false, focus: null }); await pageConnections(); });
  if (ds.connAdd) return act(async () => { Object.assign(connUi, { open: ds.connAdd, adding: true, focus: null }); await pageConnections(); });
  if (ds.connClose !== undefined) return act(async () => { Object.assign(connUi, { open: null, adding: false }); await pageConnections(); });
  if (ds.connSave !== undefined) return act(async () => {
    connUi.adding = false;
    const saved = await api("/api/connections", { method: "POST", body: connectionBody(t.closest("[data-conn-form]")) });
    const health = await api(`/api/connections/${encodeURIComponent(saved.id)}/test`, { method: "POST" });
    toast(`Đã lưu ${saved.id}: ${(HEALTH[health.state] || HEALTH.unconfigured)[1]}${health.detail ? ` — ${health.detail}` : ""}`, health.state === "error");
    connUi.focus = saved.id;
    await pageConnections();
    if (saved.use === "mcp" && health.state === "ok") {
      // a server just saved: show its tools so people see what the AI gets and which run unattended
      const box = $(`[data-tools-box="${CSS.escape(saved.id)}"]`);
      box?.closest("details")?.setAttribute("open", "");
      await showMcpTools(saved.id);
    }
  });
  if (ds.connTools) return act(() => showMcpTools(ds.connTools));
  if (ds.selfReview !== undefined) return act(async () => {
    const r = await api("/api/self-improve/review", { method: "POST" });
    toast(r.ticket ? `Đã mở ${r.ticket}` : "Không có gì để soi");
    await pageSetup();
  });
  if (ds.toolsPick) {
    const box = t.closest("[data-tools-box]");
    const suggested = JSON.parse(box.dataset.suggested || "[]");
    for (const el of box.querySelectorAll("[data-tool]")) el.checked = ds.toolsPick === "readonly" && suggested.some((g) => globRe(g).test(el.dataset.tool));
    box.dataset.allowed = ds.toolsPick === "readonly" ? JSON.stringify(suggested) : "[]";
    return;
  }
  if (ds.toolsSave) return act(async () => {
    const allowed = pickedTools(t.closest("[data-tools-box]"));
    await api(`/api/connections/${encodeURIComponent(ds.toolsSave)}/allowed-tools`, { method: "PUT", body: { allowed_tools: allowed } });
    toast(`${ds.toolsSave}: ${allowed.length ? `tự chạy ${allowed.join(", ")}` : "tool nào cũng hỏi trước"}`);
    await pageConnections();
  });
  if (ds.connTest) return act(async () => {
    const health = await api(`/api/connections/${encodeURIComponent(ds.connTest)}/test`, { method: "POST" });
    toast(`${ds.connTest}: ${(HEALTH[health.state] || HEALTH.unconfigured)[1]}${health.detail ? ` — ${health.detail}` : ""}`, health.state === "error");
    connUi.focus = ds.connTest;  // the result and the models it found stay in view
    await pageConnections();
  });
  if (ds.connRemove) {
    if (!confirm(`Gỡ kết nối ${ds.connRemove}? Tài liệu đã lấy qua nó cũng bị xoá.`)) return;
    return act(async () => { await api(`/api/connections/${encodeURIComponent(ds.connRemove)}`, { method: "DELETE" }); await pageConnections(); });
  }
  if (ds.linkAdd !== undefined && key) {
    const text = prompt("Ticket này … ticket nào? Ví dụ: AO-14 phụ thuộc · AO-20 liên quan · AO-9 thay thế");
    const m = (text || "").trim().match(/^([A-Za-z][A-Za-z0-9]*-\d+)\s*(.*)$/);
    if (!m) return;
    const relation = LINK_WORDS[m[2].trim().toLowerCase()] || "relates";
    return act(async () => { await api(`/api/tickets/${key}/links`, { method: "POST", body: { other: m[1].toUpperCase(), relation } }); await refresh(key); });
  }
  if (ds.linkRm && key) {
    const [relation, other] = ds.linkRm.split("|");
    return act(async () => { await api(`/api/tickets/${key}/links`, { method: "POST", body: { other, relation, remove: true } }); await refresh(key); });
  }
  if (ds.pkCreate) return act(async () => {
    const name = ($("[data-pk-new]")?.value || "").trim().toLowerCase();
    if (!name) { toast("Đặt tên cho bộ chuẩn riêng", true); return; }
    await api("/api/doc-pack", { method: "PUT", body: { name, base: ds.pkCreate } });
    const own = JSON.parse($("[data-pack-box]").dataset.own || "{}");
    await api("/api/doc-profile", { method: "PUT", body: { scope: ds.scope, pack: name, rules: own.rules || {} } });
    toast(`Đã tạo bộ chuẩn ${name} cho lớp này`);
    await pageStandard(ds.scope);
  });
  if (ds.pkSave) return act(async () => {
    const pick = (attr) => Object.fromEntries([...document.querySelectorAll(`[${attr}]`)].map((el) => [el.getAttribute(attr), el.value]));
    const reviews = Object.fromEntries(Object.entries(pick("data-pk-review")).map(([k, v]) => [k, v.split("\n")]));
    const r = await api("/api/doc-pack", { method: "PUT", body: { name: ds.pkSave, templates: pick("data-pk-template"), instructions: pick("data-pk-instr"), reviews, yaml: $("[data-pk-yaml]")?.value } });
    toast(`Đã lưu bộ chuẩn ${r.name}`);
    await renderPackBox(r.name, $("[data-std-form]")?.dataset.scope || "office", JSON.parse($("[data-pack-box]").dataset.own || "{}"));
  });
  if (ds.repoSync !== undefined) return act(async () => { const r = await api("/api/docs-repo/sync", { method: "POST" }); toast(r.error ? `Đồng bộ lỗi: ${r.error}` : `Đã đồng bộ (${r.commits.length} commit)`, !!r.error); await pageKb(); });
  if (ds.repoFile) return act(async () => {
    const f = await api(`/api/docs-repo/file?path=${encodeURIComponent(ds.repoFile)}&heading=${encodeURIComponent(ds.repoHeading || "")}`);
    sheet(f.path, `<div class="rev">dòng ${f.first}–${f.last} / ${f.total} <button class="btn small" data-page="kb">${icon("arrow-left")} Kiến thức</button></div><div class="doc">${md(f.text)}</div>`);
  });
  if (ds.grow !== undefined && key) {
    const text = prompt("Bổ sung gì vào epic? (yêu cầu mới, link tài liệu…)");
    if (!text || !text.trim()) return;
    return act(async () => { await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "grow", text: text.trim() } }); toast("Đã bổ sung: AI phân tích phần mới"); await refresh(key); });
  }
  if (ds.flow && key) return act(async () => { await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "flow", stage: ds.flow } }); toast("Đã đổi quy trình"); await refresh(key); });
  if (ds.waive && key) {
    state.bypass[key] = { waive: ds.waive, text: "" };
    renderPane(key);
    return $(`[data-pane="${CSS.escape(key)}"] [data-bypass-text]`)?.focus();
  }
  if (ds.force !== undefined && key) {
    state.bypass[key] = state.bypass[key]?.force ? undefined : { force: true, status: state.details[key]?.detail?.ticket?.status || "todo", text: "" };
    renderPane(key);
    return $(`[data-pane="${CSS.escape(key)}"] [data-bypass-text]`)?.focus();
  }
  if (ds.bypassCancel !== undefined && key) { delete state.bypass[key]; renderPane(key); return; }
  if (ds.waiveSend && key) return act(async () => {
    const text = (state.bypass[key]?.text || "").trim();
    if (!text) return;
    await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "waive", check: ds.waiveSend, text } });
    delete state.bypass[key];
    toast(`Đã miễn ${ds.waiveSend}`);
    await refresh(key);
  });
  if (ds.forceSend !== undefined && key) return act(async () => {
    const form = state.bypass[key] || {};
    const text = (form.text || "").trim();
    if (!text || !form.status) return;
    await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "force", status: form.status, text } });
    delete state.bypass[key];
    toast(`Đã ép trạng thái ${form.status}`);
    await refresh(key);
  });
  if (ds.cmd && key) return act(async () => { await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: ds.cmd } }); await refresh(key); });
  if (ds.send !== undefined && key) {
    const box = $("[data-steer]", pane);
    const text = box.value.trim();
    if (!text) return;
    return act(async () => {
      const r = await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "steer", text } });
      box.value = "";
      delete state.steer[key];
      toast(r.held ? "Đã ghi lên ticket. Đang có thẻ duyệt: AI đọc sau khi thẻ được trả lời." : "Đã gửi chỉ dẫn");
      await refresh(key);
    });
  }
  if (ds.tl && key) { state.tl[key] = ds.tl; renderPane(key); return; }
  if (ds.alertX !== undefined && key) { (state.docAlerts[key] || []).splice(Number(ds.alertX), 1); renderPane(key); return; }
  if (ds.docOpen) return act(() => openDoc(ds.docKey || key, ds.docOpen));
  if (ds.docDiff) return act(() => openDocDiff(ds.docKey || key, ds.docDiff, ds.from));
  if (ds.goto) { e.preventDefault(); return act(() => gotoItem(t)); }
  const c = t.closest("[data-card]");
  if (c) {
    const id = c.dataset.card;
    const note = ($("[data-text]", c)?.value || "").trim();
    const item = pendingItem(key, id);
    const label = t.closest("button")?.textContent.trim() || "";
    if (item?.kind === "approve_stage") {
      const p = item.payload || {};
      const draft = cardDraft(id, key);
      // errors of a gate card are shown inside the card, in plain words, and stay until the next try
      const tryIt = async (fn) => {
        draft.error = "";
        try { await fn(); } catch (err) { draft.error = plainError(err.message); renderPane(key); }
      };
      if (ds.cm) {
        draft.cm[ds.cm] = !(draft.cm[ds.cm] || draft.comments[ds.cm]);
        if (!draft.cm[ds.cm]) delete draft.comments[ds.cm];
        renderPane(key);
        [...document.querySelectorAll(`[data-card="${CSS.escape(id)}"] [data-d="comment"]`)].find((x) => x.dataset.di === ds.cm)?.focus();
        return;
      }
      if (ds.ask !== undefined) return tryIt(async () => {
        if (!note) throw new Error("Viết câu hỏi hoặc góp ý vào ô ghi chú rồi bấm Hỏi.");
        const r = await api(`/api/tickets/${key}/control`, { method: "POST", body: { cmd: "ask", text: note } });
        draft.note = "";
        toast(r.held ? "Đã ghi câu hỏi lên ticket, thẻ vẫn mở. AI đọc sau khi thẻ được trả lời; mọi người thấy ngay ở Lịch sử." : "Đã ghi câu hỏi lên ticket, thẻ vẫn mở.");
        await refresh(key);
      });
      if (ds.approve !== undefined) {
        const ok = ds.approve === "1";
        const comments = gateRemarks(draft);
        const why = !ok && p.gate !== "knowledge" && !note && !comments.length ? "Cần ghi chú, hoặc ít nhất một góp ý ở từng mục, khi trả lại."
          : ok ? gateBlock(p, draft) : "";
        if (why) { draft.error = why; renderPane(key); return; }
        const extra = ok && p.doc_core ? gateAnswer(p, draft) : {};
        return answerCard(key, id, { approved: ok, note: note || undefined, ...(comments.length ? { comments } : {}), ...extra }, label);
      }
    }
    if (ds.answer !== undefined) return answerCard(key, id, { answer: ds.answer }, ds.answer);
    if (ds.answerText !== undefined && note) return answerCard(key, id, { answer: note }, note);
    if (ds.remember) return answerCard(key, id, { approved: true, remember: ds.remember }, label).then((r) => r && toast("Đã ghi nhớ: lần sau không hỏi lại"));
    if (ds.approve !== undefined) return answerCard(key, id, { approved: ds.approve === "1", note: note || undefined }, label);
    if (ds.choice !== undefined) return answerCard(key, id, { choice: ds.choice, note: note || undefined }, label);
    if (ds.proposeCreate !== undefined) {
      const items = (state.drafts[id] || []).map((d) => ({ ...d, title: d.title.trim(), project_id: d.project_id || null }));
      return answerCard(key, id, { approved: true, items }, label).then((r) => {
        if (!r) return;
        delete state.drafts[id];
        toast(`Đã tạo ${(r.response?.created || []).join(", ")}`);
        for (const e of r.response?.errors || []) toast(e, true);
      });
    }
    if (ds.learn) {
      state.drafts[id][t.closest("[data-n]").dataset.n] = ds.learn === "keep";
      return renderPane(key);
    }
    if (ds.learnSave !== undefined) {
      const items = Object.entries(state.drafts[id] || {}).map(([n, keep]) => ({ n: Number(n), keep }));
      return answerCard(key, id, { approved: true, items }, label).then((r) => {
        if (!r) return;
        delete state.drafts[id];
        toast(`Đã giữ ${(r.response?.kept || []).length} mục`);
      });
    }
    if (ds.proposeDrop !== undefined) {
      if (!confirm("Bỏ hết các ticket được đề xuất?")) return;
      return answerCard(key, id, { approved: false }, label).then((r) => {
        if (!r) return;
        delete state.drafts[id];
        toast("Đã bỏ đề xuất");
      });
    }
  }
  if (ds.revoke) return act(async () => { await api(`/api/grants/${ds.revoke}/revoke`, { method: "POST" }); renderSide(); });
  if (ds.createTask !== undefined) return act(async () => {
    const f = (n) => ($(`[data-f="${n}"]`)?.value || "").trim();
    const ticket = await api("/api/tasks", { method: "POST", body: { title: f("title"), description: f("description"), template: f("template") || null, project_id: f("project_id") || null, owner_user_id: f("owner_user_id") || null, mode: f("mode"), model: f("model"), effort: f("effort"), priority: f("priority") || "medium" } });
    $("#overlay").hidden = true;
    await loadBoard();
    openTicket(ticket.key);
  });
  if (ds.addRule !== undefined) return act(async () => {
    const r = (n) => ($(`[data-r="${n}"]`).value || "").trim();
    const kind = r("kind");
    const text = r("body");
    const spec = kind === "guideline" ? {} : JSON.parse(text || "{}");
    const files = FILE_KINDS.includes(kind) ? globList(r("files")) : [];
    const body = { title: r("title"), kind, scope: "global", stage: r("stage") || "any", body: kind === "guideline" ? text : "", spec: withFiles(spec, files) };
    await api("/api/rules", { method: "POST", body });
    await pageRules();
  });
  if (ds.ruleOpen) return act(() => pageRule(ds.ruleOpen));
  if (ds.ruleEdit) return act(() => pageRule(ds.ruleEdit, true));
  if (ds.ruleSave) return act(async () => {
    const v = (n) => ($(`[data-re="${n}"]`)?.value || "").trim();
    const body = { title: v("title"), stage: v("stage") || "any" };
    if (ds.ruleKind === "guideline") {
      // the other keys of the spec are kept: the form shows only when.paths and files
      const { rule } = await api(`/api/rules/${ds.ruleSave}`);
      body.body = v("body");
      body.spec = withFiles(withPaths(rule.spec, globList(v("paths"))), globList(v("files")));
    } else {
      const spec = JSON.parse(v("spec") || "{}");
      body.spec = FILE_KINDS.includes(ds.ruleKind) ? withFiles(spec, globList(v("files"))) : spec;
    }
    await api(`/api/rules/${ds.ruleSave}`, { method: "PUT", body });
    await pageRule(ds.ruleSave);
  });
  if (ds.ruleApprove) return act(async () => { await api(`/api/rules/${ds.ruleApprove}/approve`, { method: "POST" }); await pageRules(); });
  if (ds.ruleDisable) return act(async () => { await api(`/api/rules/${ds.ruleDisable}/disable`, { method: "POST" }); await pageRules(); });
  if (ds.kb) return act(async () => { await api(`/api/kb/${ds.kb}/status`, { method: "POST", body: { status: ds.kbStatus } }); await pageKb(); });
  if (ds.memoryForget) {
    if (!confirm(`Bỏ memory #${ds.memoryForget}? AI không còn thấy nó trong prompt hay khi tìm kiếm.`)) return;
    return act(async () => { await api(`/api/memories/${ds.memoryForget}/forget`, { method: "POST" }); await pageKb(); });
  }
  if (ds.teamSave) return act(async () => {
    const box = $(`[data-team-form="${CSS.escape(ds.teamSave)}"]`);
    const v = (n) => ($(`[data-t="${n}"]`, box)?.value || "").trim();
    const team = (await api("/api/team")).teams.find((t) => t.id === ds.teamSave);
    // MCP servers are kept by the office as they are (their view here holds no secret): only the other settings go back
    const settings = { ...Object.fromEntries(Object.entries(team.settings || {}).filter(([k]) => k !== "mcp_servers")), model: v("model") || null };
    await api(`/api/teams/${ds.teamSave}`, { method: "PUT", body: { name: team.name, jira_project_key: v("jira_project_key") || null, confluence_space: v("confluence_space") || null, settings } });
    toast("Đã lưu");
    await pageSetup();
    await loadBoard();
  });
});

// What is typed or chosen on a card (and in the composer) goes into its draft at once.
function draftInput(e) {
  const el = e.target;
  const key = el.closest?.("[data-pane]")?.dataset.pane;
  if (!key) return;
  if (el.hasAttribute("data-steer")) { state.steer[key] = el.value; return; }
  const c = el.closest("[data-card]");
  if (!c || !el.dataset.d) return;
  const draft = cardDraft(c.dataset.card, key);
  const di = el.dataset.di || "";
  if (el.dataset.d === "note") draft.note = el.value;
  else if (el.dataset.d === "accept") draft.accept[di] = el.value;
  else if (el.dataset.d === "comment") draft.comments[di] = el.value;
  else if (el.dataset.d === "task") {
    const [task, field] = di.split(":");
    (draft.tasks[task] ||= {})[field] = field === "keep" ? el.checked : el.value;
    if (field === "keep") el.closest(".spawn-row")?.classList.toggle("off", !el.checked);
  }
  syncCard(c, key);
}

document.addEventListener("input", (e) => {
  proposalInput(e); draftInput(e); bypassInput(e);
  if (e.target.matches?.("[data-model-q]")) filterModelBrowser(e.target.value);
  if (e.target.matches?.("[data-side-q]")) { state.sideQuery = e.target.value; renderSidebar(); }
});

// <details> of a card opened or closed by the person: remembered too (toggle does not bubble: capture).
document.addEventListener("toggle", (e) => {
  const part = e.target.dataset?.part;
  const c = part && e.target.closest("[data-card]");
  const key = c?.closest("[data-pane]")?.dataset.pane;
  if (c && key) cardDraft(c.dataset.card, key).open[part] = e.target.open;
}, true);

document.addEventListener("change", (e) => {
  proposalInput(e);
  draftInput(e);
  const aiBlock = e.target.closest?.("[data-ai-block]");
  if (aiBlock) syncAiSave(aiBlock);
  if (e.target.dataset?.testCheck) act(async () => {
    await api("/api/setup/tests", { method: "POST", body: { [e.target.dataset.testCheck]: e.target.checked } });
    toast(`${e.target.dataset.testCheck}: ${e.target.checked ? "bật" : "tắt"} (mặc định chung)`);
  });
  const prioritized = e.target.dataset?.ticketPriority !== undefined && e.target.closest("[data-pane]")?.dataset.pane;
  if (prioritized) act(async () => {
    const ticket = await api(`/api/tickets/${prioritized}/priority`, { method: "POST", body: { priority: e.target.value } });
    toast(`${prioritized}: ưu tiên ${priorityLabel(ticket.priority)}`);
    await refresh(prioritized);
  });
  if (e.target.dataset?.metrics) act(() => pageMetrics($('[data-metrics="project"]').value, Number($('[data-metrics="days"]').value)));
  if (e.target.dataset?.budget) act(async () => {
    const value = Math.max(0, Number(e.target.value) || 0);
    await api("/api/setup/budget", { method: "POST", body: { [e.target.dataset.budget]: value } });
    toast(value ? `Trần chi phí: ${value} USD` : "Trần chi phí: không giới hạn");
  });
  if (e.target.dataset?.restartWait !== undefined) act(async () => {
    const minutes = Number(e.target.value);
    if (!(minutes > 0)) { toast("Nhập số phút lớn hơn 0; chưa lưu gì"); return pageSetup(); }
    await api("/api/setup/restart", { method: "POST", body: { wait_min: minutes } });
    toast(`Khởi động lại khi rảnh: chờ tối đa ${minutes} phút`);
  });
  if (e.target.dataset?.testScope !== undefined) act(async () => {
    const scope = e.target.value;
    await api("/api/setup/tests", { method: "POST", body: { scope } });
    toast(`Test mỗi vòng: ${e.target.selectedOptions[0].textContent}`);
  });
  if (e.target.dataset?.gateTests !== undefined) act(async () => {
    const files = e.target.value.split("\n").map((line) => line.trim()).filter(Boolean);
    await api("/api/setup/tests", { method: "POST", body: { merge_gate_tests: files } });
    toast(`Chốt nhanh: ${files.length} file test (mặc định chung)`);
  });
  if (e.target.dataset?.gateCap !== undefined) act(async () => {
    const seconds = Number(e.target.value);
    if (e.target.value.trim() === "" || !(seconds >= 0)) { toast("Nhập số giây ≥ 0; chưa lưu gì"); return pageSetup(); }
    await api("/api/setup/tests", { method: "POST", body: { merge_gate_cap_s: seconds } });
    toast(seconds ? `Trần chốt nhanh: ${seconds} s` : "Chốt nhanh: không cảnh báo theo thời gian");
  });
  if (e.target.dataset?.roundLimit !== undefined) act(async () => {
    const limit = Number(e.target.value);
    if (e.target.value.trim() === "" || !Number.isInteger(limit) || limit < 0) {
      // an emptied box must not turn the limit off: 0 (no limit) is only saved when typed
      toast("Nhập số nguyên ≥ 0 (0 = không giới hạn); chưa lưu gì");
      return pageSetup();
    }
    const r = await api("/api/setup/tests", { method: "POST", body: { round_limit: limit } });
    toast(`Số vòng sửa check tối đa: ${roundLimitText(r.round_limit)} (mặc định chung)`);
  });
  const id = e.target.dataset?.permMode;
  if (id) act(async () => { await api(`/api/projects/${id}/permissions`, { method: "POST", body: { mode: e.target.value } }); toast("Đã đổi quyền của AI cho dự án"); await pageSetup(); });
  const queue = e.target.dataset?.oneAtATime;
  if (queue) act(async () => {
    const res = await api(`/api/projects/${queue}/one-at-a-time`, { method: "POST", body: { enabled: e.target.checked } });
    toast(res.runs_one_at_a_time ? "Dự án chạy từng ticket một" : `Đã tắt chạy từng ticket một${res.released ? `, thả ${res.released} ticket đang chờ` : ""}`);
    await pageSetup();
  });
});

// A closed tab forgets the cards answered on it and their places (AO-38).
function forgetAnswered(key) {
  for (const [id, done] of Object.entries(state.answered)) if (done.key === key) delete state.answered[id];
  delete state.cardOrder[key];
}

// The pane whose cards the mouse is on (AO-38). Leaving them folds the cards answered there and lets their box take
// its own height again. Cards are drawn anew on every render, so this listens on the document.
function cardsUnder(el) {
  return el?.closest?.(".cards")?.closest("[data-pane]")?.dataset.pane || null;
}

function trackCards(e) {
  const now = cardsUnder(e.type === "mouseout" ? e.relatedTarget : e.target);
  const was = state.overCards;
  if (now === was) return;
  state.overCards = now;
  if (!was) return;
  for (const done of Object.values(state.answered)) if (done.key === was) done.folded = true;
  renderPane(was);
}

document.addEventListener("mouseover", trackCards);
document.addEventListener("mouseout", trackCards);

// The VIỆC list keeps its order while the mouse is on the sidebar; leaving it puts the board's order back (AO-38).
$("#sidebar").addEventListener("mouseenter", () => { state.overSide = true; });
$("#sidebar").addEventListener("mouseleave", () => { state.overSide = false; renderSidebar(); });

document.addEventListener("keydown", (e) => {
  // chat boxes: Enter sends, Shift+Enter is a new line (never while an input method is composing a word)
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.target.matches("[data-steer], [data-text], [data-chat-input]")) {
    const send = e.target.matches("[data-chat-input]") ? $("[data-chat-send]") : e.target.matches("[data-steer]") ? $("[data-send]", e.target.closest("[data-pane]")) : $("[data-answer-text]", e.target.closest("[data-card]"));
    if (send) { e.preventDefault(); send.click(); }
  }
  const typing = e.target.closest?.("input, textarea, select, [contenteditable]");
  if (!typing && !e.ctrlKey && !e.metaKey && !e.altKey && !e.isComposing && shortcut(e.key)) { e.preventDefault(); return; }
  if (e.key === "Escape" && $("#lightbox")) { closeLightbox(); return; }
  if (e.key === "Escape" && $("#model-browser")) { closeModelBrowser(); return; }
  if (e.key === "Escape" && !$("#overlay").hidden) closeSheet();
});

// Every answer of a card goes through here (AO-38): the card turns "answered" as soon as the office has the answer and
// the ticket reloads behind it; a failed answer leaves the card open with the error inside. Returns the office's
// reply, null when it failed.
async function answerCard(key, id, body, label) {
  const item = pendingItem(key, id);
  const draft = cardDraft(id, key);
  draft.error = "";
  const pane = $(`.pane[data-pane="${CSS.escape(key)}"]`);
  // no second click while the answer is on its way
  for (const button of pane?.querySelectorAll(`[data-card="${CSS.escape(id)}"] button`) || []) button.disabled = true;
  if (item) state.sending[id] = { key, item };
  let reply;
  try {
    reply = await api(`/api/interactions/${id}/answer`, { method: "POST", body });
  } catch (err) {
    delete state.sending[id];
    draft.error = plainError(err.message);
    renderPane(key);
    return null;
  }
  delete state.sending[id];
  if (item) state.answered[id] = { key, item, label, who: meName(), folded: state.overCards !== key };
  delete state.cardDrafts[id];
  renderPane(key);
  act(() => refresh(key));
  return reply;
}

async function refresh(key) {
  if (key === CHAT) { await loadChat(); renderChat(); renderSidebar(); return; }
  await loadBoard();
  if (key && state.open.includes(key)) await loadTicket(key);
  renderPanes();
}

let boardTimer = null;
const refreshing = new Set();
function soon(key) {
  if (key) refreshing.add(key);
  clearTimeout(boardTimer);
  boardTimer = setTimeout(async () => {
    const keys = [...refreshing].filter((k) => state.open.includes(k));
    refreshing.clear();
    await act(loadBoard);
    await act(reloadClosed); // a ticket may just have closed
    for (const k of keys) await act(() => loadTicket(k));
    if (keys.some((k) => paneKeys().includes(k))) renderPanes();
  }, 400);
}

// Board first, then the open tabs (a closed ticket is not on the board but its pane must still refresh).
function keyOfTicketId(id) {
  const onBoard = state.board.tickets.find((t) => t.id === id);
  if (onBoard) return onBoard.ticket;
  return state.open.find((key) => ticketInfo(key)?.id === id || state.details[key]?.detail.ticket.id === id);
}

let wsDropped = false;
const caughtUp = new Set();  // runs the page already reloaded a ticket for

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`);
  ws.onmessage = (msg) => {
    const { kind, data } = JSON.parse(msg.data);
    const conv = state.chat.conv?.id;
    if (conv && kind === "chat.message" && data.message?.conversation_id === conv) {
      if (!state.chat.messages.some((x) => x.id === data.message.id)) state.chat.messages.push(data.message);
      if (data.message.author_kind !== "user") Object.assign(state.chat, { thinking: false, draft: "", tool: "" });
      renderChat();
      return;
    }
    if (kind === "workspace.changed") {
      ides.get(IDE + data.ref)?.ide.changed(data.path, data.by);
      return;
    }
    if (conv && kind === "chat.delta" && data.conversation_id === conv) {
      // the answer as the AI writes it; the finished message replaces it
      state.chat.thinking = true;
      state.chat.draft = data.reset ? "" : (state.chat.draft || "") + data.text;
      state.chat.tool = data.reset ? data.tool || "" : "";
      renderDraft();
      return;
    }
    if (conv && (kind === "run.started" || kind === "run.finished") && data.run?.conversation_id === conv) {
      state.chat.thinking = kind === "run.started";
      if (kind === "run.finished") Object.assign(state.chat, { draft: "", tool: "" });
      if (kind === "run.finished") act(async () => { await loadChat(); renderChat(); });
      else renderChat();
      return;
    }
    if (conv && kind.startsWith("interaction.") && (data.interaction?.payload?.conversation_id === conv)) {
      act(async () => { await loadChat(); renderChat(); renderSidebar(); });
      return;
    }
    if (kind === "office.restart") {
      state.restart = data;
      renderSidebar();
      return;
    }
    if (kind === "run.usage") {
      const key = state.runTicket[data.run_id] || keyOfTicketId(data.ticket_id);
      const st = key ? state.details[key]?.stage?.status : null;
      if (st) {
        st.ticket_usage = addUsage(st.ticket_usage, data.delta);  // review runs count for the ticket, not the stage (AO-46)
        if (!data.purpose) st.usage = addUsage(st.usage, data.delta);
        if (paneKeys().includes(key)) renderPane(key);
      }
      return;
    }
    if (kind === "run.event" && data.activity) {
      // the sidebar dot follows the tool its run waits for between two loads of the board (AO-16 AC-5)
      const item = state.board.tickets.find((t) => t.run_id === data.run_id);
      const waiting = item ? nextWaiting(item.waiting, data.activity, data.at) : null;
      if (item && waiting !== item.waiting) { item.waiting = waiting; renderSidebar(); }
      const key = state.runTicket[data.run_id];
      if (key) {
        (state.acts[data.run_id] ||= []).push({ seq: data.seq, at: data.at, ...data.activity });
        if (paneKeys().includes(key)) renderPane(key);
        // the AI is working but the page still says queued / waiting (its "started" was missed): load the ticket again
        if (state.details[key] && state.details[key].stage?.status !== "working" && !caughtUp.has(data.run_id)) { caughtUp.add(data.run_id); soon(key); }
      } else if (!caughtUp.has(data.run_id)) {
        // a run this page never heard of (it started while the page was not connected): load the open tickets again
        caughtUp.add(data.run_id);
        for (const k of state.open) refreshing.add(k);
        soon(null);
      }
      return;
    }
    if (kind === "run.started" && data.run?.ticket_id) {
      const key = keyOfTicketId(data.run.ticket_id);
      if (key) { state.runTicket[data.run.id] = key; state.acts[data.run.id] = []; }
      soon(key);
      return;
    }
    if (kind === "doc.state" && data.ticket_id) { // an approved document stopped matching: a banner on its ticket
      const key = keyOfTicketId(data.ticket_id);
      if (key) (state.docAlerts[key] ||= []).push({ key: data.key, state: data.state, action: data.action });
      soon(key);
      return;
    }
    if (["ticket.updated", "ticket.stage", "ticket.steps", "ticket.comment", "ticket.document", "interaction.created", "interaction.resolved", "interaction.updated", "run.finished", "access.changed", "ticket.artifact"].includes(kind)) {
      const id = data.ticket?.id || data.ticket_id || data.interaction?.ticket_id || data.run?.ticket_id;
      soon(id ? keyOfTicketId(id) : null);
    }
  };
  ws.onopen = () => {
    // connected again after the office restarted or the network dropped: what happened meanwhile was not heard
    if (wsDropped) { for (const k of state.open) refreshing.add(k); soon(null); }
    wsDropped = false;
  };
  ws.onclose = () => { wsDropped = true; setTimeout(connect, 2000); };
}

// Selects and text fields that act on change.
document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.dataset?.repoQ !== undefined) return act(() => repoSearch(el.value));
});

(async () => {
  await firstBoard();
  // a link from Telegram or a colleague: /team#AO-12 opens that ticket
  const linked = decodeURIComponent(location.hash.slice(1));
  if (/^[A-Za-z][A-Za-z0-9]*-\d+$/.test(linked)) {
    if (!state.open.includes(linked)) state.open.push(linked);
    state.focus = linked;
    save();
  }
  // tabs stay across reloads, closed tickets included; loadTicket drops a tab only when the ticket is gone (404)
  if (state.focus && !state.open.includes(state.focus)) state.focus = state.open[0] || null;
  renderTabs();
  renderPanes();
  for (const key of paneKeys()) await loadPane(key);
  // other tabs off the board (closed or gone): load them too, for their name and dot, or drop them on 404
  for (const key of state.open.filter((k) => !paneKeys().includes(k) && !state.board.tickets.some((t) => t.ticket === k))) await act(() => loadTicket(key));
  renderTabs();
  renderPanes();
  connect();
  setInterval(() => act(loadBoard), 30000);
  setInterval(tickNow, 1000);
})();

window.addEventListener("hashchange", () => {
  const linked = decodeURIComponent(location.hash.slice(1));
  if (/^[A-Za-z][A-Za-z0-9]*-\d+$/.test(linked)) openTicket(linked);
});

