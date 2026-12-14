# Mimions as a cloud IDE with a live AI pair

Date: 2026-12-14 · Status: in progress · Branch: team-copilot

## Goal

A VS Code-like workspace in the browser: file tree, editor, diff of the AI's changes, and an AI chat panel that keeps
one live session, streams its answer as it is written, and can edit the files directly. Next to it, the existing ticket
flow (stages, gates, approval history) runs bigger work in the background. First on the local app, then deployable to
a cloud host.

## Where the AI flow stands (2026-12-14)

- Chat: one Claude session per (AI, conversation), kept in the `sessions` table and resumed on every message. Each
  message still starts a new CLI process (`ClaudeSDKClient` per turn): a few seconds of start-up, and the transcript is
  read again from disk. Answers reach the UI per block (text, tool call), not per token. Chat tools are read-only.
- Ticket stages: one session per stage attempt; a new stage or a retry starts from the ticket's documents (on purpose).
- Sessions live on the local disk under the CLI's config dir, keyed by working directory: a restarted container or a
  different folder cannot resume.

## What the SDK already offers (claude-agent-sdk 0.2.165)

| Need | SDK feature |
| --- | --- |
| No start-up per message | keep one `ClaudeSDKClient` connected per open chat; `query()` again on the same client |
| Token streaming | `include_partial_messages=True` → `StreamEvent` (content_block_delta) |
| Sessions that survive restarts / other hosts | `session_store` (`SessionStore` protocol: `append`, `load`); resume materialises the transcript from the store |
| Undo the AI's edits | `enable_file_checkpointing=True` + `client.rewind_files(...)` |
| Stop a turn | `client.interrupt()` |

## Phases

1. **Live chat session** — a `LiveSessions` manager: one connected client per chat while someone uses it (closed after
   an idle timeout or on shutdown), messages sent to it in order, partial text streamed to the web as `chat.delta`
   events, the final message stored as today. Sessions mirrored into SQLite through a `SessionStore` adapter so resume
   works after a restart and is no longer tied to one folder.
2. **Workspace view** — file tree and file reader/editor for a project (path-safe API inside the project root), the
   diff of uncommitted changes, open files in tabs next to the chat.
3. **AI edits in chat** — an "edit" mode for a chat bound to a project: write tools in a dedicated git worktree of the
   chat, every AI turn a checkpoint the person can keep or roll back; promote the result to a ticket/PR.
4. **Cloud foundation** — per-person accounts instead of one shared login link, opt-in non-loopback binding behind
   HTTPS, a container image, one sandbox per workspace, API-key auth for Claude (a personal Claude Code login is not
   for a service used by others).
5. **Ideas from industry systems**: see the table below.

## Status (2026-12-14)

- **Phase 1, done.**
  - What was built:
    - `runtimes/claude_sdk.py` keeps one connected client per chat (`TurnSpec.live_key`).
    - A new client starts when the model, folder, prompt or tools change. One also starts after a failed or parked turn.
    - A client is closed after 10 minutes idle, and when the office shuts down.
    - Partial text goes out as `text_delta`. The executor publishes it as `chat.delta` on the bus and never writes it to
      `run_events`.
    - The chat's memories moved from the system prompt into each message's prompt, so the system prompt stays the same
      and the process survives across messages.
    - `runtimes/session_store.py` with migration 0028 mirrors transcripts into SQLite. `runs.get_session` resumes from
      another folder when the database holds the transcript.
  - Measured with haiku in the browser:
    - First answer: 7.2 s.
    - Next answer: 0.9 s.
    - About ten partial renders before the message.
    - A resume after closing remembers the conversation.
- **Phase 2, done.**
  - What was built:
    - `web/workspace_api.py` serves `project:<id>` and `ticket:<KEY>` with tree, file, save and changes. It stays
      inside the root and out of `.git`, and symlinks pointing outside are hidden.
    - A save needs the sha of the text the person opened, otherwise it returns 409.
    - Writes are allowed only in a ticket's worktree or a project worked on directly.
    - `static/team/ide.js` is the IDE tab: tree, tabs, editor, Ctrl+S, changes. It opens from "💻 Code" on a ticket and
      "💻 Mở code" on a project.
    - Unsaved edits survive tab switches.
  - Search across the workspace (text files, skipping dependencies and binaries). A hit opens the file at its line.
  - When the AI edits a file of the workspace in a ticket run, the executor publishes `workspace.changed` with
    `by: "ai"`. An open file with no unsaved edit reloads, and the Changes view refreshes. If the person has unsaved
    edits, they are told that their save will be refused.
  - Chat has a stop button (`POST /api/copilot/stop`). The text written so far is kept, and the live process takes the
    next message: measured 1.9 s, against 21 s when it was restarted.
  - Checked in a headless browser: open, edit, save, see the diff, a stale save refused, reopen.
- **Phase 3, partly done.**
  - Built: hand-over between a person and the AI on a ticket. A person edits the ticket's worktree in the IDE, and the
    edit is noted on the ticket (comment kind `edit`). The note wakes nobody, and the AI's next run reads it with the
    other new comments.
  - Not built yet:
    - an edit mode for chat (a worktree per chat);
    - checkpoints and rewind;
    - promote to ticket.
- **Follow-ups:**
  - Done: at start-up, transcripts that no session refers to and that have been quiet for a day are pruned (`DbSessionStore.prune`).
  - Kiro runs ignore `live_key` (one process per turn, as before).

## Lessons from Uber, Netflix, ByteDance, AWS (research 2026-12-14)

Some metrics below come from secondary write-ups of talks, so treat them as approximate. Unverified items are left out.

- **Uber** ([uReview](https://www.uber.com/en-GB/blog/ureview/), 2025-08; [Efficient software factory](https://www.uber.com/gb/en/blog/efficient-software-factory/), 2026-08):
  - Review in CI, with a second model grading every comment by confidence, deduplication, and a "useful / not useful" vote that tunes thresholds. Precision over volume.
  - Background agents ("Minion") on warm remote dev pods that start in seconds. They validate inside the loop (lint autofix, checks) and stop at a draft PR with a table of the checks they ran.
  - Active cost control: cheaper models for subagents, medium effort by default, a 1-hour prompt cache for interactive sessions, budget alerts.
- **Netflix** (QCon SF 2026 talk, secondary write-up):
  - A root AGENTS.md plus architecture decision records (ADRs) as the agents' rules.
  - One MCP tool serving a commit-pinned code graph.
  - A review agent that reports only confirmed blockers, each with evidence and the rule it breaks. Humans merge.
  - The performance agent drafts fixes from profiling data and validates them with tests plus a canary.
- **ByteDance**:
  - [BitsAI-CR](https://arxiv.org/abs/2501.15134): a rule checker followed by a verifier filter. Usefulness is measured by how many flagged lines developers later changed ("outdated rate").
  - [Trae Agent](https://arxiv.org/html/2507.23370v1): several candidate patches, those failing regression tests dropped, a selector picks one.
  - [MarsCode Agent](https://arxiv.org/html/2409.00899v2): code knowledge graph plus language server. Edit blocks instead of unified diffs.
- **AWS**:
  - [Q Developer Java upgrade](https://docs.aws.amazon.com/amazonq/latest/qdeveloper-ug/how-CT-works.html): plan, then step-by-step build and test, then a planned-vs-changed summary with the diff. Nothing touches your files until you accept.
  - [Kiro autonomous agent](https://kiro.dev/docs/autonomous-agent/sandbox): one sandbox per task that keeps its files with the session so a person can reattach. Triggered by an issue label, a comment or cron. Every run ends in a PR; nothing auto-merges.
- **Stripe Minions** ([part 1](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents), 2026-02), the closest to Mimions:
  - Started from a Slack thread.
  - Warm devboxes, ready in about 10 s.
  - "Blueprints": fixed steps (lint, push) mixed with agent steps.
  - At most two CI rounds, then a human reviews.

### What Mimions takes from them

| # | Idea | Where in Mimions | Effort |
| --- | --- | --- | --- |
| 1 | Live session per chat, streamed answer, transcript in the database | phase 1 (this branch) | M |
| 2 | Same workspace for chat and background work: a person can open a ticket's worktree in the IDE, edit, and hand it back | phases 2–3 | M |
| 3 | Checks table and planned-vs-changed summary on the approval card | stages: the PR / build gate | S |
| 4 | Fixed steps around agent steps, capped fix rounds | stages already run builtin checks; cap the fix loop | S |
| 5 | Review with a grader and a usefulness vote, report blockers with evidence and rule | review stage | M |
| 6 | Scoped rules / ADRs loaded only for the files touched | rules + document standard | S |
| 7 | Cost control: budget per project with alerts, cost per run shown, cheaper model for subagents | usage service | S–M |
| 8 | One sandbox per task, warm, reattachable | phase 4 (cloud) | L |

## Test plan

Every phase: unit tests with the fake runtime, API tests through the FastAPI test client, a live check against the
running app (browser), and the full suite green. Live AI checks (real Claude) only where the fake cannot show the
behaviour (streaming, resume through the store), with a small model.
