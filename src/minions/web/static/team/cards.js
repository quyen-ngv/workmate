// What stays put under the mouse (AO-38): a pane's cards keep their places and an answered card stays (marked) until
// the page reloads; the VIỆC list keeps the order it was drawn in while the mouse is on it.
// Pure functions: the page (team.js) and its tests (tests/js, node) use the same ones.

// The page puts icon("check") before it.
export function answeredText(label, who) {
  return `Đã trả lời: ${label} · ${who}`;
}

// order: the card ids the pane showed last; pending: the open cards; answered: id → {item} answered on this page.
// Cards already shown keep their places (an answered one too), new ones go last.
export function cardList(order, pending, answered) {
  const open = new Map((pending || []).map((item) => [item.id, item]));
  const shown = [];
  for (const id of order || []) {
    const item = answered[id]?.item || open.get(id);
    if (item) shown.push(item);
  }
  const placed = new Set(shown.map((item) => item.id));
  for (const item of pending || []) if (!placed.has(item.id)) shown.push(item);
  return shown;
}

// "Cần tôi" (AO-52): the board's tickets waiting for the viewer. Its button counts this same list.
export function inboxTickets(tickets) {
  return tickets.filter((t) => t.needs_viewer);
}

// A line the office posts in a chat; one about a ticket ends with a link that opens it (AO-52).
export function systemLine(message, esc) {
  const key = message.meta?.ticket_key;
  const link = key ? ` <a href="#${esc(key)}" data-open="${esc(key)}">#${esc(key)}</a>` : "";
  return `<div class="chat-sys">${esc(message.body)}${link}</div>`;
}

// frozen: the ticket keys in the order the list was drawn (null: not frozen). Rows take the board's latest data.
export function sideOrder(frozen, tickets) {
  if (!frozen) return tickets;
  const byKey = new Map(tickets.map((t) => [t.ticket, t]));
  const kept = frozen.filter((key) => byKey.has(key)).map((key) => byKey.get(key));
  const known = new Set(frozen);
  return [...kept, ...tickets.filter((t) => !known.has(t.ticket))];
}
