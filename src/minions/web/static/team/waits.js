// The "Thời gian chờ" tables of the Số đo page (AO-47), without the DOM (tests/js/waits.test.mjs).

// every reason the office keeps (services/waits.py REASONS), in the order the table shows them
export const WAIT_REASONS = [
  ["queue", "Hàng dự án (chạy từng ticket một)"],
  ["overlap", "Cùng sửa một đoạn code"],
  ["blocker", "Chờ ticket chặn"],
  ["capacity", "Hết chỗ chạy"],
  ["quota", "Chờ hạn mức AI"],
  ["budget", "Vượt ngân sách"],
  ["paused", "Tạm dừng"],
  ["restart", "Chờ khởi động lại"],
  ["human", "Chờ người"],
];

export function hours(seconds) {
  return Math.round((Number(seconds) || 0) / 360) / 10;
}

export function waitLabel(reason) {
  const found = WAIT_REASONS.find(([id]) => id === reason);
  return found ? found[1] : reason;
}

// one row per reason, a reason without data shows 0
export function reasonRows(waits) {
  const byReason = new Map((waits?.reasons || []).map((r) => [r.reason, r]));
  return WAIT_REASONS.map(([reason, label]) => ({ reason, label, hours: hours(byReason.get(reason)?.seconds), count: byReason.get(reason)?.count || 0 }));
}

// one row per ticket, with the reason it waited longest for
export function ticketRows(waits) {
  return (waits?.tickets || []).map((t) => {
    const [top] = Object.entries(t.reasons || {}).sort((a, b) => b[1] - a[1]);
    return { key: t.key, hours: hours(t.seconds), top: top ? waitLabel(top[0]) : "" };
  });
}
