# How Mimions drives the AI CLIs, and how it keeps memory and rules

Date: 2026-12-14 · Status: R1, M1–M5 done; R3, R4, M6 later · Branch: mimions-cloud-ide

The owner asked Mimions to improve itself in this phase, in two areas:

1. how it drives the AI through the Claude Agent SDK and Kiro CLI (sessions, resume, streaming, interrupt, permissions,
   errors and retries, rate limits, cost, context size);
2. how the agent keeps memory and rules (scopes, when it writes and reads them, how they reach the prompt, keeping the
   context small, correcting and forgetting).

The method is the one of [2026-11-03-self-improve-loop.md](2026-11-03-self-improve-loop.md): items go to a Mimions
office as tickets, Mimions does them on a copy of its own repository, a person reviews the diff and takes what is good.
The project stays lean: a change should delete or simplify before it adds a layer.

## Sources

- **Hermes Agent** (NousResearch), read from its source (installed under `%LOCALAPPDATA%\hermes\hermes-agent`):
  `tools/memory_tool.py`, `agent/background_review.py`, `agent/prompt_builder.py`, `agent/context_compressor.py`,
  `agent/retry_utils.py`, `agent/error_classifier.py`, `agent/curator.py`.
- **Claude Code**: [memory](https://code.claude.com/docs/en/memory), [skills](https://code.claude.com/docs/en/skills),
  [hooks](https://code.claude.com/docs/en/hooks), [context window](https://code.claude.com/docs/en/context-window),
  [Agent SDK (Python)](https://code.claude.com/docs/en/agent-sdk/python),
  [session storage](https://code.claude.com/docs/en/agent-sdk/session-storage), the API
  [memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool) and
  [context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing).
- **OpenAI Codex CLI**: [AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
  [config reference](https://learn.chatgpt.com/docs/config-file/config-reference),
  [memories](https://learn.chatgpt.com/docs/customization/memories).
- **Others**: [Kiro steering](https://kiro.dev/docs/steering/), [Kiro ACP](https://kiro.dev/docs/cli/acp/) and
  [context](https://kiro.dev/docs/cli/chat/context/), [OpenHands condenser](https://docs.openhands.dev/sdk/guides/context-condenser),
  [Letta memory blocks](https://docs.letta.com/guides/agents/memory-blocks), Anthropic's
  [effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) and
  [effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents).
  The earlier comparison of memory systems (removed with the old research notes in f25ad3d) is still in git:
  `git show f25ad3d~1:"research_notes/So sánh open source agent/memory_knowledge_systems.md"`.

## Lessons

### Driving the CLIs

| Source | Practice | Mimions today | Change |
| --- | --- | --- | --- |
| Hermes `retry_utils.py`, `error_classifier.py` | About 25 failure reasons, each with a recovery: retry, wait for the reset, compress, give up. "Retry-After" and "resets in…" are parsed. | `engine/failures.py` has 5 kinds. A rate limit is recognised only from Claude's `RateLimitEvent` / 429 status. Kiro's throttling text is an "AI error" (a person clicks Thử lại). A rate limit with no reset time re-runs **at once**, so it can loop. | **R1**: one rate-limit pattern for both runtimes; no reset time → wait `rate_limit_wait_s`; a wait named in the error text wins. |
| Claude Agent SDK | The CLI already retries API errors (`CLAUDE_CODE_MAX_RETRIES`, default 10). Retry on top only after that. | 30 s / 120 s / 300 s tries on network and start-up failures, on top of the CLI's own. | Keep. Nothing to add. |
| Agent SDK `ClaudeSDKClient` | One connected client takes many `query()` calls; `interrupt()` keeps the process. | Live client per chat; stop keeps the process (cloud IDE phase 1). Ticket stages start one process per turn, by design (a fresh session per stage attempt). | Keep. |
| Agent SDK `get_context_usage()`, `compact_boundary` | How full the context is, after each turn; compaction is announced. | `compacted` events are logged; the fill level is not known. Kiro's `contextUsagePercentage` is ignored. | **R3** (later): record the fill level per turn; start a fresh session from the dossier past ~80% instead of letting the CLI compact mid-stage. |
| Agent SDK `max_budget_usd`, Hermes `cost_threshold_usd` | A cost ceiling per session. | Cost is recorded per run and stage; there is no ceiling. | **R4** (later): an optional cost ceiling per stage attempt that parks the ticket for a person. |
| Codex sandbox/approval modes, Claude `setting_sources` | Pin what the agent reads from the machine; explicit permission tiers. | `setting_sources=[]`, `strict_mcp_config`, `verbatim_prompts`; four access levels per repo; every tool call through `OfficeGate`, for Kiro too. | Keep. Already at the level of the references. |
| Kiro ACP | No system prompt; `session/load` restores the history. | Office instructions open the first message of a session; a reload does not repeat them. | Keep. |

### Memory and rules

| Source | Practice | Mimions today | Change |
| --- | --- | --- | --- |
| Hermes memory snapshot; Claude Code `MEMORY.md` at session start | Memory goes into the context **once per session**, so it never piles up and the prompt cache holds. | The chat puts up to 2,500 characters of memories into **every** message of a resumed live session: the same lines again and again. | **M1** (done): a chat is told each memory once per session; an edited memory is told again. |
| Hermes `memory` tool (add / patch / remove by text), Claude API memory tool (`str_replace`, `delete`) | The model corrects and forgets its own notes. | `memory_save` only adds. Nobody can edit or delete a memory any more (the memory page went in f25ad3d). `engine/compaction.py` is no longer called by anything. | **M2**: `memory_update` and `memory_forget` for the AI's own memories; ids shown wherever memories are listed; dead compaction code deleted. |
| Claude Code auto memory (per repository), Codex AGENTS.md per directory | Project knowledge stays with the project. | Memories are per actor / position / office. A lesson about one repository ("tests run with mvn") is put in front of every other project's tickets. | **M3**: a memory learned in a project's ticket or chat belongs to that project unless the AI says it holds everywhere; prompts load the project's and the general ones; `memory_search` still searches all. |
| Hermes char caps (2,200 / 1,375), Claude Code 200 lines / 25 KB, "refuse and say why" | A write that is too long is refused with the reason, so the model shortens it. | A memory over 1,000 characters is **cut silently**. | **M4**: memories up to 400 characters; a longer one is refused with a message asking for one short sentence. |
| Hermes context files (head + tail cut, a marker naming what was dropped), Codex `project_doc_max_bytes` | Never cut an instruction file without saying so. | A guideline is cut at 1,200 characters with "…", `rule_search` at 1,500: a long CLAUDE.md imported as a rule loses its end without a word. | **M5** (done): every cut says how much was cut and where the rest is (the file in the project folder, or `rule_search <id>`). |
| Claude Code `.claude/rules` with `paths:`, Kiro steering `fileMatch`, Cursor `globs` | Rules that load only when matching files are touched. | Rules have scopes (global / team / project / repo) and stages, no file globs. | **M6** (later): only if prompts grow; the 8,000-character budget with `rule_search` for the rest works today. |
| Hermes background review every 10 turns; Codex memories after 6 h idle; Letta "dreaming" | A separate pass decides what to keep. | The AI saves with `memory_save` during the work; the close stage writes knowledge items people confirm. | Not now: M2 lets the AI curate in place, and the knowledge gate already covers durable team knowledge. |
| Codex `max_unused_days`, Hermes curator (stale after 14 days unused) | Memories nobody used are dropped. | `use_count` counts how often a memory was put in a prompt, not whether it helped. | Not now. Revisit when an office has hundreds of memories. |

## Plan (in order)

1. **R1 rate limits** — done by Mimions (AO-1), taken as is: `failures.RATE_LIMIT` / `rate_limit_wait`, one check in
   `Executor._turn`, `Settings.rate_limit_wait_s`, tests in `tests/test_run_resilience.py`.
2. **M2 memory_update / memory_forget** — done by Mimions (AO-2), taken with one cut (the forget reason is not stored:
   the logged tool call keeps it). `engine/compaction.py`, its test and `meta_model` deleted.
3. **M1 chat memories once per session** — done by hand (`engine/executor.py`, test in `tests/test_copilot_chat.py`).
4. **M5 cuts that say where the rest is** — done by hand (`Rule.excerpt`, test in `tests/test_rules.py`).
5. **M3 project memories** and **M4 short memories** — done by hand (migration 0029, `services/memory.py`,
   `memory_save everywhere=true`, tests in `tests/test_knowledge.py`).
6. Later, when measured need appears: R3 context fill level, R4 cost ceiling, M6 path-scoped rules.

## Self-run log

2026-12-14, temporary office (`MIMIONS_HOME` in `%TEMP%`, `ai_model: claude-haiku-5-5`) on a clone of this branch with
M1/M3/M4/M5 committed as its base; workflow `quick`, mode `assume`. Claude Opus answered the cards as the owner.

| Ticket | Item | Runs · cost · time | Result | What the run showed |
| --- | --- | --- | --- | --- |
| AO-1 | R1 | 5 runs · $0.27 · 41 min | taken as is | Plan precise (file:line, the 4 AC). The approval note (keep 429/quota tight, test the misses) was followed: negative tests for `rate limiter.ts`, `exit code 4290`, `rate_limit.py`. Its own review added 2 commits. **The full suite could not go green in the office**: 3 tests failed because the office's env for AI commands (`GIT_AUTHOR_*`, `NODE_EXTRA_CA_CERTS`, `executor.py`) leaks into the tests. The AI checked them on the base commit and asked well, but proposed a follow-up ticket after being told not to. Fixed by hand in `tests/conftest.py`. |
| AO-2 | M2 | 4 runs · $0.36 · 45 min | taken, one cut | Found `meta_model` (used only by compaction) and the stale `RunKind.SYSTEM` comment by itself. Ignored the plan-approval note to not store the forget reason; its review then kept adding small commits (a non-text `content` refused) and was stopped. |

Also seen: the project queue (one ticket at a time) holds the next ticket while the first waits at a card; the
`stop` control only pauses, so the queue was released with the project switch. The command guard logged "PID file …
names a process outside this run" for every shell command of the build (the `uv run` wrapper's PID); harmless, but
noise. Scope stages read 0.6–1.2 M cached tokens on Haiku: cheap, but the dossier and sources are read in full.

The 200× repeat of the touched test files found 6 failures in 31,200 runs, older than this work: on Windows a
PowerShell command's PID file is still held while it is written, so the test helper `written()` and
`CommandGuard.close()` (`unlink` at the end of a run) raised `PermissionError`. Both now treat that as "not yet" /
"leave it".
