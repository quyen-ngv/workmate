// AO-103: the first steps screen (src/minions/web/static/team/onboarding.js). Run: node --test tests/js/*.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";

import { runnableModel, showWelcome, welcomeSteps } from "../../src/minions/web/static/team/onboarding.js";

function setup({ token = false, apiKey = false, kiro = [], projects = [] } = {}) {
  return {
    projects,
    ai: { kiro: { models: kiro } },
    connections: { claude_token: { configured: token }, claude_api_key: { configured: apiKey } },
  };
}

function providers(...connections) {
  return [{ name: "jira_cloud", connections: [] }, { name: "openai_compatible", connections }];
}

const DEEPSEEK = { id: "deepseek", enabled: true, secret_ref: "conn_deepseek", health: { state: "ok" }, config: { base_url: "https://api.deepseek.com", models: { "deepseek-chat": {} } } };

test("AC-13 a saved Claude token is a model that runs", () => {
  assert.equal(runnableModel(setup({ token: true }), []), true);
});

test("AC-13 a saved Claude API key is a model that runs", () => {
  assert.equal(runnableModel(setup({ apiKey: true }), []), true);
});

test("AC-13 one Kiro model is a model that runs", () => {
  assert.equal(runnableModel(setup({ kiro: [{ value: "claude-sonnet-4.5", name: "Claude Sonnet 4.5" }] }), []), true);
});

test("AC-13 a provider in error is not a model that runs", () => {
  assert.equal(runnableModel(setup(), providers({ ...DEEPSEEK, health: { state: "error" } })), false);
});

test("AC-13 a provider turned off is not a model that runs", () => {
  assert.equal(runnableModel(setup(), providers({ ...DEEPSEEK, enabled: false })), false);
});

test("AC-13 nothing set up is no model that runs", () => {
  assert.equal(runnableModel(setup(), []), false);
});

test("AC-15 a provider on, healthy and with its key is a model that runs", () => {
  assert.equal(runnableModel(setup(), providers(DEEPSEEK)), true);
});

test("AC-13 the three steps say which are done", () => {
  const steps = welcomeSteps({ projects: 1, runnable: false, tickets: 0 });

  assert.deepEqual(steps.map((s) => [s.id, s.done]), [["project", true], ["model", false], ["task", false]]);
});

test("AC-13 an office without a project shows the screen", () => {
  assert.equal(showWelcome({ projects: 0, runnable: true, hidden: false }), true);
});

test("AC-13 an office without a model that runs shows the screen", () => {
  assert.equal(showWelcome({ projects: 1, runnable: false, hidden: false }), true);
});

test("AC-14 a hidden screen stays hidden", () => {
  assert.equal(showWelcome({ projects: 0, runnable: false, hidden: true }), false);
});

test("AC-15 a project and a model that runs hide the screen", () => {
  assert.equal(showWelcome({ projects: 1, runnable: true, hidden: false }), false);
});
