// What a running turn waits for (AO-16): the tool called longest ago without a result, how long, and when that reads
// as a wait (over 60 s) or a warning (over 180 s). An office check is never a warning: a test suite may take minutes.
// Pure functions: the page (team.js) and its tests (tests/js, node) use the same ones.

export const WAIT_SHOW_S = 60;
export const WAIT_WARN_S = 180;
export const QUIET_WARN_S = 180;  // no tool running and nothing new for this long: maybe stuck (AO-19)
// Tools whose result waits for the office's checks: the time is the checks' time (activity.py CHECKING_TOOLS)
const CHECKING_TOOLS = new Set(["stage_complete"]);

function isWait(a) {
  return a.status === "running" && Boolean(a.call_id) && a.kind !== "check" && !CHECKING_TOOLS.has(a.fields?.tool);
}

function toolOf(a) {
  return a.fields?.tool || a.kind;
}

// acts: the activity lines of the running turn, a running line already replaced by its result (same call_id)
export function waitingOf(acts) {
  let oldest = null;
  for (const a of acts || []) {
    if (!isWait(a)) continue;
    if (!oldest || (Date.parse(a.at) || 0) < (Date.parse(oldest.at) || 0)) oldest = a;
  }
  return oldest ? { tool: toolOf(oldest), since: oldest.at, call_id: oldest.call_id } : null;
}

// The board's "waiting" of a ticket after one more activity line of its run (the board itself reloads every 30 s).
export function nextWaiting(waiting, a, at) {
  if (waiting && a.call_id === waiting.call_id && a.status !== "running") return null;
  if (!waiting && isWait(a)) return { tool: toolOf(a), since: at, call_id: a.call_id };
  return waiting;
}

export function secondsSince(since, now = Date.now()) {
  const at = Date.parse(since || "");
  return Number.isNaN(at) ? 0 : Math.max(0, Math.floor((now - at) / 1000));
}

// "none" | "wait" | "warn"
export function waitLevel(seconds) {
  if (seconds <= WAIT_SHOW_S) return "none";
  return seconds > WAIT_WARN_S ? "warn" : "wait";
}

export function waitLabel(tool, seconds) {
  return `đang chờ ${tool} · ${seconds}s`;
}

// The wait of one tool now: its level and the words to show ("" while it is still short).
export function waitView(tool, since, now = Date.now()) {
  if (!tool) return { level: "none", text: "" };
  const seconds = secondsSince(since, now);
  const level = waitLevel(seconds);
  return { level, text: level === "none" ? "" : waitLabel(tool, seconds) };
}

export function elapsed(seconds) {
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, "0")}s`;
}

// The last line of a running turn's timeline. line: {what, since, busy, waitTool, waitSince}.
export function nowText(line, now = Date.now()) {
  const wait = waitView(line.waitTool, line.waitSince, now);
  if (wait.text) return { text: wait.text, warn: wait.level === "warn" };
  const seconds = secondsSince(line.since, now);
  const quiet = !line.busy && seconds > QUIET_WARN_S;
  return { text: `${line.what} · ${elapsed(seconds)}${quiet ? " · lâu không có hoạt động mới, có thể đang kẹt" : ""}`, warn: quiet };
}

// The stage's tokens after one more message of its running turn (bus "run.usage", AO-16 AC-6): a new object.
export function addUsage(usage, delta) {
  const out = { ...(usage || {}) };
  for (const [k, n] of Object.entries(delta || {})) out[k] = (out[k] || 0) + n;
  return out;
}

// The restart a person asked for (AO-41), from GET /api/restart (null before it loads): the sidebar's status line
// with its buttons (cmd: what the click sends) and the Settings button.
export function restartView(status) {
  const button = { disabled: !status?.supervised || Boolean(status?.pending), hint: status && !status.supervised ? "chạy office bằng minions supervise để dùng" : "" };
  if (!status?.pending) return { line: null, button };
  const cancel = { label: "Huỷ", cmd: "cancel" };
  const buttons = status.overdue ? [{ label: `Chờ thêm ${Number(status.wait_min)} phút`, cmd: "extend" }, { label: "Cắt luôn", cmd: "now" }, cancel] : [cancel];
  return { line: { text: `Chờ ${status.waiting} lượt xong để khởi động lại`, buttons }, button };
}

// The page's band while the office holds new ticket runs for the AI quota (AO-79), from /api/board quota_hold
// ({until: Unix seconds or null, utilization: 0–1 or null, kind: the limit that holds, AO-82}); null when nothing is
// held. The time is the browser's.
export function quotaText(hold) {
  if (!hold) return null;
  const kind = String(hold.kind || "");
  const limit = kind === "five_hour" ? " 5 giờ" : kind.startsWith("seven_day") ? " 7 ngày" : "";
  const used = hold.utilization == null ? "" : ` (đã dùng ${Math.round(Number(hold.utilization) * 100)}%)`;
  const until = hold.until == null ? null : new Date(Number(hold.until) * 1000);
  const again = until ? ` · chạy lại ~${String(until.getHours()).padStart(2, "0")}:${String(until.getMinutes()).padStart(2, "0")}` : "";
  return `Office đang giữ ticket mới vì hạn mức AI${limit}${used}${again}`;
}

// The page's band while a merged change of the office's code waits for its restart (AO-83), from /api/board
// restart_hold ({ticket, since, runs}); null when nothing is held.
export function restartHoldText(hold) {
  if (!hold) return null;
  const runs = Number(hold.runs);
  const left = runs > 0 ? `chờ ${runs} lượt dừng ở bước kế` : "đang khởi động lại";
  return `Office khởi động lại sau merge ${hold.ticket}: ${left}`;
}

// The label of a ticket under "Đang hẹn" (AO-92), from its due_at ("2027-01-03", or an ISO time: its date part).
export function dueText(dueAt) {
  const [, month, day] = String(dueAt).slice(0, 10).split("-");
  return `hẹn ${day}/${month}`;
}

// The sidebar's "Đang chạy n/m" (AO-92), from /api/board slots: ticket runs holding a slot / the scheduler's cap now.
export function slotsText(slots) {
  return `Đang chạy ${Number(slots?.running || 0)}/${Number(slots?.capacity || 0)}`;
}

// The text of a timeline line: the AI's reasoning folds to one short line, a click opens it whole (AO-16 AC-13).
export function lineText(a) {
  return a.kind === "thinking" ? "Suy nghĩ" : a.title;
}
