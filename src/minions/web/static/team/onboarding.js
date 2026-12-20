// The first steps screen of a new office (AO-103 AC-13..15), without the DOM (tests/js/onboarding.test.mjs): add a
// project, connect a model, give the first task. It shows while the office has no project or no model that runs.

import { PROVIDER_USE, providerState, READY } from "./picker.js";

export const HIDDEN_KEY = "ao.welcome.hidden";

// Whether the office has a model that runs now (AO-103 BR-2): Claude signed in (token or API key), Kiro signed in
// (it named its models), or a model provider connection on, healthy and with its key. `adapters` is GET /api/connections.
export function runnableModel(setup, adapters) {
  const c = setup?.connections || {};
  if (c.claude_token?.configured || c.claude_api_key?.configured) return true;
  if ((setup?.ai?.kiro?.models || []).length) return true;
  const providers = (adapters || []).find((a) => a.name === PROVIDER_USE)?.connections || [];
  return providers.some((connection) => providerState(connection) === READY);
}

// The three steps with whether each is done.
export function welcomeSteps({ projects, runnable, tickets }) {
  return [
    { id: "project", label: "Thêm project (repo) cho AI làm việc", done: projects > 0, button: "Mở Cài đặt" },
    { id: "model", label: "Kết nối model AI: Claude, Kiro hoặc một nhà cung cấp", done: runnable, button: "Mở Kết nối › Model AI" },
    { id: "task", label: "Giao việc đầu tiên cho AI", done: tickets > 0, button: "Giao việc" },
  ];
}

export function showWelcome({ projects, runnable, hidden }) {
  return !hidden && (projects === 0 || !runnable);
}
