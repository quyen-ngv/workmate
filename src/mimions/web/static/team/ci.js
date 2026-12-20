// CI of a ticket's pull request at stage pr (AO-26): the `ci` of /api/tickets/{key}/stage as the page shows it.
// Pure functions: the page (team.js) and its tests (tests/js, node) use the same ones.

export const CI_LABEL = { green: "CI xanh", red: "CI đỏ", running: "CI đang chạy", none: "không có CI" };
const CI_CLASS = { green: "done", red: "failed", running: "", none: "" };  // chip colours of team.css

// The link of a check as the code host gave it, only when it is http(s): the card puts it in an href.
export function ciLink(url) {
  return /^https?:\/\//i.test(url || "") ? url : "";
}

// ci: {status, failed, rounds, limit, waiting, people}; rounds = red commits the AI was woken for in this stage pr run
export function ciView(ci) {
  const status = Object.hasOwn(CI_LABEL, ci?.status) ? ci.status : "none";
  let note = "";
  if (ci?.people) note = "người tự xử lý";
  else if (ci?.waiting) note = "chờ người quyết";
  return {
    label: CI_LABEL[status],
    cls: CI_CLASS[status],
    failed: status === "red" ? [...(ci?.failed || [])] : [],
    rounds: `${ci?.rounds || 0}/${ci?.limit || 2}`,
    note,
  };
}
