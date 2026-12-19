// AO-34: what the Rules page sends as a rule's spec. Run: node --test tests/js/rules.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { globList, ruleFiles, withFiles, withPaths } from "../../src/mimions/web/static/team/rules.js";

test("AC-11 the glob box gives one glob per comma", () => {
  assert.deepEqual(globList(" src/web/**, db/** ,"), ["src/web/**", "db/**"]);
});

test("AC-11 an empty glob box gives no glob", () => {
  assert.deepEqual(globList("  "), []);
});

test("AC-11 a check keeps its command when a glob is added", () => {
  assert.deepEqual(withFiles({ cmd: ["mvn", "-q", "verify"] }, ["db/**"]), { cmd: ["mvn", "-q", "verify"], files: ["db/**"] });
});

test("AC-11 the list shows the globs of a rule", () => {
  assert.equal(ruleFiles({ spec: { files: ["src/web/**", "db/**"] } }), "src/web/**, db/**");
});

test("AC-11 a rule without globs shows nothing", () => {
  assert.equal(ruleFiles({ spec: {} }), "");
});

test("AC-12 a new glob replaces the old one and keeps when.paths", () => {
  const spec = { when: { paths: ["*.py"] }, files: ["src/web/**"] };
  assert.deepEqual(withFiles(spec, ["src/api/**"]), { when: { paths: ["*.py"] }, files: ["src/api/**"] });
});

test("AC-12 an emptied glob box removes files", () => {
  assert.deepEqual(withFiles({ files: ["src/web/**"], timeout_s: 60 }, []), { timeout_s: 60 });
});

test("AC-12 an edit of the repo-file box keeps files", () => {
  assert.deepEqual(withPaths({ files: ["src/web/**"] }, ["*.py"]), { files: ["src/web/**"], when: { paths: ["*.py"] } });
});

test("AC-12 an emptied repo-file box removes when", () => {
  assert.deepEqual(withPaths({ when: { paths: ["*.py"] }, files: ["src/web/**"] }, []), { files: ["src/web/**"] });
});
