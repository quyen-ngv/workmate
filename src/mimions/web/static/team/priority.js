// A ticket's priority as people pick and read it (AO-47), without the DOM (tests/js/waits.test.mjs).

export const PRIORITIES = [
  ["critical", "Khẩn cấp"],
  ["high", "Cao"],
  ["medium", "Thường"],
  ["low", "Thấp"],
];

export function priorityLabel(priority) {
  const found = PRIORITIES.find(([id]) => id === priority);
  return found ? found[1] : "Thường";
}

export function priorityOptions(chosen = "medium") {
  return PRIORITIES.map(([id, label]) => `<option value="${id}" ${id === chosen ? "selected" : ""}>${label}</option>`).join("");
}
