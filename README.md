# minions

One AI engineer working with your team. The AI takes tickets through stages and stops at each gate for people
to approve. Anyone may approve anything, their own request too; the history keeps who approved and when. Web UI
and Telegram.

The AI runs on your local **Claude Code** login (subscription) through the Claude Agent SDK, or on Kiro CLI. No
Docker, no server: one Python process and one SQLite file.

## How it works

One AI engineer ("Copilot") works with people. A ticket goes through stages with gates people pass (one
approval, from anyone): **understand → [approve] → plan → [approve] → build → pr → [merge] → close → [people
confirm the knowledge]**. Nobody is registered: on the web you act as the machine's owner unless you set a name
for your browser (click the name at the bottom of the sidebar); on Telegram your Telegram name is recorded. Design: [docs/plans/2026-10-31-team-copilot-design.md](docs/plans/2026-10-31-team-copilot-design.md).

**Run it:** double-click `run.bat` (Windows) or run `./run.sh` (macOS, Linux, WSL). It installs what is
needed and opens the web page. Everything else is done on the web, under **Cài đặt** and **Team**:

1. Add a repo: its folder on this machine, its team, and its test/build/lint commands. The repo's
   `CLAUDE.md`, `AGENTS.md` and `.kiro/steering` are imported as rules.
2. Optionally connect Telegram, Jira + Confluence and Bitbucket. Each one is verified before it is saved.
3. Press **+** to give the AI a task.

You need Python 3.12, [uv](https://docs.astral.sh/uv/), git and a logged-in Claude Code. The same steps can be
scripted from the terminal:

```sh
uv run minions init                                   # creates the AI engineer, checks this machine (doctor)
uv run minions team set --jira BIL                    # --jira: issues labelled "ai" become tickets
uv run minions project add billing --path F:/code/billing      # the repo the AI works in (git worktree per ticket)
uv run minions project set billing --repo-url acme/billing --profile '{"test": ["mvn","-q","test"]}'
uv run minions task "Hoàn tiền VIP 60 ngày" --owner Lan --project billing   # --owner: who asked (a name)
uv run minions serve                                  # web: /team (herdr-like) · Telegram: /task, topic per ticket
```

- Connections (credentials stay in `<data>/secrets`, never shown to the AI): every outside system (Jira, Confluence,
  Bitbucket Server / Data Center or Bitbucket Cloud, GitHub…) is one connection; databases go through an MCP server, made on the web
  page Cài đặt › Kết nối or with
  `connections add <id> --use <adapter> --config '<json>' [--scope team:<id>] [--write] [--secret-file token.json]`
  (e.g. `--use bitbucket_server --config '{"base_url": "https://git.company.vn", "projects": ["PAY"]}'`); the secret
  comes from the file or a prompt, never from the command line. `connections list | test <id> | remove <id>`;
  `doctor` checks each connection, TLS, proxy, `git ls-remote` of bound projects and the AI CLI. The old
  `jira login` / `bitbucket` commands are gone (an office that used them gets its connections created once, at the
  next start). `resource add` is for shared environments.
- Rules: `rules add … --scope team:<id>` / web Rules page / `/rule` on Telegram; repo `CLAUDE.md`, `AGENTS.md`,
  `.kiro/steering/*.md` are imported with `rules import <project>`.
- Small, clear changes (a layout fix, a typo, a config value) take the **quick** workflow: one short plan, one
  approval, the change, its PR. The AI switches to it by itself from the understand stage (or back to the full
  workflow when the change turns out bigger); people can switch it with the ⇄ button on the ticket.
- Permissions per repo (Settings): **read-only** (every change asks), **workspace** (default: edits, read-only
  commands, local git and the repo's test/build commands run; the network, other folders and unknown programs
  ask), **folder** (anything whose paths stay in the code folder runs, any program included) or **full**. "Always allow" on an approval card is remembered for that repo, by command prefix.
- Runtime per team: Claude (default) or Kiro CLI (`ai_model: kiro` in config.yaml or the team settings). Settings › AI
  picks the model (`kiro:<model id>`: the list comes from a Kiro session or `kiro-cli chat --list-models`) and the
  effort (`ai_effort: low | medium | high | xhigh | max`), applied only where the model offers it. Kiro's credits per
  turn show next to the tokens.
- The team UI opens on a chat with the office AI: people say what they need, the AI asks what is missing, proposes
  tickets with the workflow that fits (epic, code, quick, research, doc, automation) on one card to approve, and puts
  buttons to the page where something must be set up (repository, connections, rules, knowledge, document standard).
- Settings › Chuẩn tài liệu shows the pack in use (templates, the AI's writing instructions, review criteria) and
  edits a pack of the unit's own that extends it (`<data_dir>/packs/<name>/`, only what differs is written).
- Documents repository: `docs_repo: docs` in config.yaml keeps every epic, story, document and knowledge item as a
  Markdown file in a git folder (`epics/<KEY>-<name>/stories/<KEY>-<name>/design.md`, `knowledge/…`), within seconds of
  a change, committed when the office goes quiet. Edits made there (an editor, Kiro, a pushed commit) come back as new
  revisions. `docs_remote` (+ `docs_connection` for the token) pushes it and pulls on the code host's push event. The
  AI searches it with `docs_search` / `docs_grep` / `docs_read`; people from the Kiến thức page. Stories link to each
  other with `Phụ thuộc:` / `Liên quan:` / `Thay thế:` lines in their documents (docs/specs/2026-11-16-doc-graph-and-repo.md).
- Demo without the LLM: `uv run py scenarios/team_demo.py --home F:/_ao_demo`. Live run with Claude:
  `uv run py scenarios/live_e2e.py --home F:/_ao_live` (uses tokens).

## Requirements

- Windows 11, macOS or Linux; Python 3.12 (`py` on Windows); [uv](https://docs.astral.sh/uv/); git
- Claude Code logged in (`claude` once, interactively). The SDK ships its own CLI binary and reuses that login.

## Quick start (web UI)

```bash
uv sync
uv run minions serve        # opens http://localhost:8765/login?t=… in your browser
```

The login link is printed in the terminal and stays the same across restarts (the token is kept in
`~/.minions/secrets/web_token`). In the UI, chat with the AI or press **+** to give it a task; set up the
team's Jira, Confluence and MCP servers in **Team** and repositories in **Cài đặt**.

The server binds to 127.0.0.1 only. Do not expose it. Use a tunnel with authentication if you need remote
access.

## Telegram (optional)

The office can be mirrored into one private Telegram group with **Topics** turned on. Each ticket and chat
becomes a topic. Messages flow both ways. Decisions show up as cards with buttons; to answer a question, reply
to its card.

1. In Telegram, open @BotFather, send `/newbot` and copy the token (`123456789:AA…`).
2. Provide the token in one of these ways. They are checked in this order:
   - an environment variable (`MINIONS_TELEGRAM_TOKEN`, `TELEGRAM_BOT_TOKEN` or `TELEGRAM`);
   - `uv run minions telegram <token>`, which stores it in `~/.minions/secrets/telegram_token`;
   - a `TELEGRAM=…` line in a `.env` file, in the folder you start from or in `~/.minions`.
3. Create a Telegram group, turn on **Topics** in its settings, and add the bot as an **admin** with
   "Manage topics" permission. Admin rights are also what let the bot read every message.
4. Start (or restart) `uv run minions serve`, then send `/start` in the group. The bot binds to that group
   `/sync` creates any missing topics.

Type `/` to see the commands, or `/menu`. `/task code Tên việc` gives the AI a task; inside a ticket's topic,
`/status`, `/steer`, `/pause`, `/resume`, `/retry` and `/merged` control it. `/tickets`, `/automations`,
`/skills`, `/inbox` and `/usage` browse; `/new_project` creates a project. Anyone in the group may act and
approve; what they do is recorded under their Telegram name. The bot ignores every other chat. To turn Telegram off, run
`uv run minions telegram --off`.

## Kiro CLI as a runtime (optional)

The AI can run on [Kiro CLI](https://kiro.dev/docs/cli/) instead of Claude. Set its **Model** to `kiro`, which
uses Kiro's default model, or to `kiro:<model id>`. The office then drives `kiro-cli acp` over the Agent Client
Protocol. It reads and writes files and runs commands for Kiro, so the same rules apply as with Claude:
workspace limits, approvals, "always allow" rules, requirement-change interrupts and the per-run stats. Office
tools such as tickets, chat and memory reach Kiro through a local MCP server.

1. Install Kiro CLI. On Windows 11, run this in PowerShell:
   `irm 'https://cli.kiro.dev/install.ps1' | iex`
2. Sign in once with `kiro-cli login`.
3. If `kiro-cli` is not on PATH, set `kiro_cli_path` in `~/.minions/config.yaml`. Set `kiro_engine: v2`
   only for an old CLI.

Kiro reports credits rather than tokens, so the usage line shows steps, files, lines and time but not tokens.

## Models & providers

Bring the models you already pay for. Everything is set up under **Kết nối › Model AI** (Connections › AI models),
and every model you connect appears in every model picker: Settings › AI, the team, a ticket, one stage of a
ticket, and **Model per stage** (reviewer, close, pr).

- **Ready-made providers**: pick a card, paste a key, press *Thêm*. The API address, suggested models, prices,
  context window and tool calling come from a snapshot of [models.dev](https://models.dev) (MIT) shipped in the
  repo. *Cập nhật danh mục* downloads a fresh copy; that button is the only time the office calls models.dev.
  Prices or flags you type on a connection always win over the catalog.
- **Claude**: the Claude card takes a Claude subscription token (`claude setup-token`) or an Anthropic API key.
  With both saved, the API key is used. With neither, the office uses the machine's own Claude login, as before.
- **Local LLMs**: when Ollama (11434), LM Studio (1234), vLLM (8000) or llama.cpp (8080) answers on
  `127.0.0.1`, a card offers to add it in one click. For Ollama it lists only models with tool calling.
- **Coding-agent CLIs**: one card per CLI shows *chưa cài* (not installed), *chưa đăng nhập* (signed out),
  *sẵn sàng* (ready) or *không kiểm được đăng nhập* (the CLI has no sign-in check), with its install and
  sign-in commands. Use the model `<prefix>` or `<prefix>:<model>`.

Keys are stored in `<data>/secrets`. The API and the page only say whether a key is saved, and keys are masked in
logs, run events and error comments. A Claude key or token reaches the Claude CLI only through its environment,
and `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` keeps it out of the shell commands the AI runs.

| Runtime | Through | Tool calls go through the office's gate | Usage measured | Resume | Tried for real |
|---|---|---|---|---|---|
| Claude (machine login / subscription token) | Claude Code CLI | yes | tokens and cost | yes | yes |
| Claude (Anthropic API key) | Claude Code CLI with `ANTHROPIC_API_KEY` | yes | tokens and cost | yes | no: fake API only |
| Kiro (`kiro`) | ACP | yes | credits | yes | yes |
| Codex (`codex`) | ACP (`codex-acp`) | no: Codex's own `workspace-write` sandbox | tokens when reported | when the CLI supports it | no: fake CLI only |
| Gemini CLI, opencode, Qwen Code | ACP | yes | tokens when reported | when the CLI supports it | no: fake CLI only |
| Copilot CLI (`copilot`), Goose (`goose`), Kimi CLI (`kimi-cli`), Mistral Vibe (`mistral-vibe`) | ACP | yes | tokens when reported | when the CLI supports it | no: fake CLI only |
| OpenAI, Gemini, xAI, Mistral, DeepSeek, Qwen, Kimi, GLM, MiniMax, OpenRouter, Together, Groq, Fireworks | OpenAI-compatible API | yes (model needs tool calling) | tokens from `usage`, cost from the price | yes (history kept by the office) | no: fake server only |
| Azure OpenAI (`api-key` header), AWS Bedrock (Bedrock API key) | their OpenAI-compatible endpoints | yes | as above | yes | no: fake server only |
| Google Vertex AI | a [LiteLLM proxy](docs/providers.md#vertex-ai-through-litellm) as a self-declared connection | yes | as above | yes | no |
| Ollama, LM Studio, vLLM, llama.cpp | OpenAI-compatible API on this machine | yes | tokens when the server reports them; cost 0 | yes | no: fake server only |

A model without tool calling cannot do ticket work: it is marked *không có tool calling* in the pickers and a run on
it does not start. Aider and Cursor CLI have no ACP mode, so there is no profile for them (see
[docs/cli-runtimes.md](docs/cli-runtimes.md)).

**A cheaper setup**: keep a strong model in Settings › AI for build (for example Claude Sonnet), and set **Model
per stage** to a cheap model with tool calling for reviewer, close and pr (for example `deepseek:deepseek-v4-pro`
or `gemini:gemini-3.8-flash`). A stage model of another provider always applies. A Claude stage model applies only
when the model above it is also Claude.

More: [docs/providers.md](docs/providers.md) (API providers, Azure, Bedrock, Vertex, local servers) and
[docs/cli-runtimes.md](docs/cli-runtimes.md) (CLI profiles).

## Quick start (terminal only)

```bash
uv run minions init                                   # ~/.minions: config + the AI engineer
uv run minions task "Hoàn tiền cho đơn VIP" --project shop
uv run minions stage AO-1                             # where the AI is
uv run minions serve --view-only                      # or plain `serve` to let the AI work
```

Data lives in `~/.minions` (override with `--home` or `MINIONS_HOME`). The ticket workspaces are in
`~/.minions/ws/<ticket>`.

### What the AI does not see

An actor sees the data of its ticket and team, not the machine owner's own files. The Claude CLI loads the owner's
auto-memory (`~/.claude/projects/<folder>/memory/MEMORY.md`) and `CLAUDE.md` files even with `setting_sources=[]`,
so every Claude run of the office (ticket, reviewer, crosscheck, chat, meta, learn) starts it with
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`. They are set last
(`PRIVATE_SOURCES_OFF` in `runtimes/claude_sdk.py`): no spec or machine env turns them back on. A repo's own
`CLAUDE.md` still reaches the AI through the office's rules.

The CLI also puts the email of the signed-in Claude account (`oauthAccount` in `~/.claude.json`) in the first
message, and has no switch for it. To keep it out, give the office a sign-in of its own (AO-98): run
`claude setup-token` on the office machine and paste the token in Cài đặt › Kết nối › "Claude: đăng nhập riêng cho
office". From the next run, every Claude run starts the CLI with `CLAUDE_CONFIG_DIR=<data>/claude-config` and
`CLAUDE_CODE_OAUTH_TOKEN`, so it never reads `~/.claude` or `~/.claude.json`; runs still count against your Claude
plan. Without a token the office runs on the machine's own sign-in, as before; "Xoá" goes back to it.

- The token lives in `<data>/secrets/claude_oauth_token`; the API and the page only say whether one is saved. Log
  lines, run events and run error comments mask it.
- The commands the AI runs never see it: the CLI drops `CLAUDE_CODE_OAUTH_TOKEN` from their env, and the office
  also sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, which drops every other credential from the env of Bash and of
  stdio MCP servers in that mode. The AI cannot read or write `<data>/claude-config` (same policy as `<data>/secrets`).
- A token the CLI refuses (expired, revoked) holds tickets in "waiting for sign-in" until a new token is saved; the
  office never falls back to `~/.claude`.
- Known limits: a token from `claude setup-token` lasts about a year and is not renewed by the office. On Windows, a
  command running as the same user could in theory read the CLI process memory with native APIs.

## Development

```bash
uv run py -m pytest -q              # unit + engine + enterprise-flow tests (fake runtime, no Claude calls), in parallel (-n auto)
uv run py -m pytest -q -n0          # the same in one process (easier to debug; tests/seed.py holds the shared DB/git templates)
```

Live scenarios (`scenarios/*_live.py`, `scenarios/team_demo.py`) run against a separate office folder, so your
own office is never touched (they use tokens).

### Lint

```bash
uv run ruff check src tests         # rules and line length are set in pyproject.toml [tool.ruff]
```

The project profile's lint command (web Cài đặt → "Lệnh lint") should be `uv run ruff check src tests`, so the
`repo:lint` check runs it at the build stage. There is no auto-formatter (`ruff format` is not used).

### Coverage

Coverage is off for a plain `pytest` run; ask for it with `--cov` (pytest-cov combines the xdist workers' data):

```bash
uv run pytest -q --cov --cov-report=lcov:.cov/lcov.info   # report in .cov/ (git-ignored, like .coverage*)
```

So that the `coverage_changed_lines` check (build stage of the code workflow) measures the lines a ticket changed,
make that the profile's test command (web Cài đặt → "Lệnh test") and declare the report:

```bash
uv run minions project set minions --profile '{"coverage": {"kind": "lcov", "path": ".cov/lcov.info", "min": 80}}'
```

`kind` is `lcov`, `cobertura` or `jacoco`; `path` is relative to the worktree; `min` is the % of changed lines that
must be covered (default 80). `--profile` merges by top-level key, so `test`, `lint` and `ui` stay as they are;
`{"coverage": null}` removes the key.

## UI evidence (screenshots taken by the AI)

Acceptance criteria tagged `[ui]` (e.g. `AC-4 [ui]: …`, also `AC-4 [ui] [review]`) need a screenshot at the build
stage when the change touches the project's UI files. The AI takes it with the office tool `ui_screenshot`: the
office starts the project's app on this machine, opens the page in headless Chrome/Edge (only localhost; requests
to other hosts are blocked), runs the clicks/fills/waits and keeps the PNG with the AC. People see the images in
the pr pane, on the gate card and in the PR description. The check `ui_evidence` fails when an AC `[ui]` has no
image and no reason ("không chụp được: …" in the handoff, or an environment error the tool recorded).

The browser is driven by playwright with the installed Chrome or Edge (nothing is downloaded):
`uv sync --extra ui` (it is also in the dev group). Without it the tool reports an environment error.

Set it up in web Cài đặt → the project's "Giao diện" fields. The commands get `AO_UI_PORT`, `AO_UI_DATA` (a fresh
temporary folder) and `AO_UI_TOKEN` (random each start) in their environment; `{port}` and `{data}` are replaced in
their arguments, `{token}` only in the URL. The app must listen on 127.0.0.1 only. For minions itself:

| Field | Value |
|---|---|
| Lệnh seed | `uv run python scripts/ui_seed.py` |
| Lệnh start | `uv run minions --home {data} serve --host 127.0.0.1 --port {port} --view-only --no-browser --token-env AO_UI_TOKEN` |
| URL | `http://127.0.0.1:{port}/login?t={token}&next=/team` |
| File UI | `src/**/static/**` |

`scripts/ui_seed.py` fills the temporary folder with a team, people and tickets at understand, build (gate card),
pr (review, AC `[review]`, AC `[ui]` with an image and one with a reason), done and cancelled. `serve --token-env`
takes the sign-in token from that variable and never writes it to `secrets/web_token`. The app is stopped and its
folder deleted when the AI's turn ends. Wait time: `profile.timeouts.ui` (default 60 s).
