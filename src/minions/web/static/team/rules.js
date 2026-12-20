// What the forms of the Rules page send as a rule's spec, without the DOM (tests/js/rules.test.mjs).

export function globList(text) {
  return String(text || "").split(",").map((x) => x.trim()).filter(Boolean);
}

// spec.files: the AI gets the rule when it reads or edits a matching file; a check runs only for matching changes (AO-34)
export function ruleFiles(rule) {
  const files = rule?.spec?.files;
  return Array.isArray(files) ? files.join(", ") : "";
}

export function withFiles(spec, files) {
  const next = { ...spec };
  delete next.files;
  return files.length ? { ...next, files } : next;
}

// spec.when.paths of a guideline: it applies only to a repository that has such a file
export function withPaths(spec, paths) {
  const next = { ...spec };
  const when = { ...next.when };
  delete next.when;
  delete when.paths;
  const kept = paths.length ? { ...when, paths } : when;
  return Object.keys(kept).length ? { ...next, when: kept } : next;
}
