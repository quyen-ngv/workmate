"""Settings: ~/.minions/config.yaml (override the home with MINIONS_HOME)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml
from pydantic import BaseModel


class SelfImprove(BaseModel):
    """The office improving its own code (services/selfimprove.py): it reads back how its runs went, opens a ticket
    on its own project, codes the fix, merges it when the tests pass and restarts on the new code (under
    `minions supervise`, which rolls back a version that does not start). Off unless asked for."""

    enabled: bool = False
    project: str | None = None  # name or id of the project of this code; None = the project whose folder runs it
    review_every_h: float = 24  # a review on a clock (0 = off)
    on_failure: bool = True  # a review when runs went wrong since the last one (failed, looping, stalled, tool errors)
    min_gap_s: float = 900  # at least this long between two reviews started by failures
    min_signals: int = 3  # a review on its own opens a ticket from this many signals, not all of them light ones
    max_open: int = 1  # self-improvement tickets open at once
    max_per_day: int = 5  # self-improvement tickets started in 24 hours
    auto_approve: bool = True  # pass the stage gates of its own tickets (requirement, plan, knowledge)
    auto_merge: bool = True  # merge its own ticket at stage pr (the project's tests run on the merge first)
    auto_restart: bool = True  # after a merge: finish the runs in progress, then restart on the new code
    # the runs in progress stop at their next tool call; past this many minutes the ones still in a tool are cut (AO-83)
    restart_yield_min: float = 5


class Settings(BaseModel):
    data_dir: Path
    key_prefix: str = "AO"
    language: str = "Vietnamese"  # language actors use with the user
    max_concurrent_runs: int = 2  # ~0.4 GB RAM per run
    # share of a quota used from which no new ticket run starts until its reset (AO-49 BR-4); 1 or more = never hold
    quota_hold: float = 0.95
    test_scope: str = "changed"  # office test checks: "changed" = tests the change needs, "all" = the whole suite every time
    # optional test checks the office does not run unless a ticket turns them on (services/test_scope.py OPTIONAL)
    checks_off: list[str] = ["flaky_rerun"]
    # The merge gate (check merge_gate): when merge_test is off, these test files (those the repo has) and the test
    # files the branch added or changed run on the merge result; past the cap it only warns (AO-50).
    merge_gate_tests: list[str] = ["tests/test_layers.py", "tests/test_static_js.py"]
    merge_gate_cap_s: float = 30
    # failed stage_complete rounds in one stage run before a person is called (a ticket may set its own); 0 = no limit
    check_round_limit: int = 3
    approval_wait_s: float = 90  # live wait before a tool call is parked for later
    default_model: str = "sonnet"
    claude_cli_path: str | None = None  # None = CLI bundled with the SDK
    kiro_cli_path: str | None = None  # None = kiro-cli on PATH (actors whose model is "kiro" or "kiro:<model>")
    kiro_engine: str = "v3"  # Kiro CLI ACP engine: "v3" (current) or "v2"
    corrective_turns: int = 1  # extra turns to make an actor set a final ticket status
    # Waits before re-running a turn that failed for a passing reason (start-up, network/API, stall): one per retry.
    transient_retry_delays_s: list[float] = [30, 120, 300]
    # A rate-limited ticket waits this long before it runs again when neither the runtime nor the error text says when.
    rate_limit_wait_s: float = 300
    # A turn that failed for the network after every retry waits for the network (AO-36): the API address of its
    # runtime is probed this often, and a person is asked after this long without it.
    network_probe_s: float = 60
    network_wait_max_s: float = 86400
    network_probe_urls: dict[str, str] = {}  # per runtime, over domain/runtime_api.py DEFAULT_API_URLS
    # Before each ticket run, check the runtime's sign-in and its API (AO-49); false when a check answers wrong.
    preflight_enabled: bool = True
    cost_cap_ticket_usd: float = 0  # a ticket pauses and asks a person once its runs cost this much (0 = no cap)
    cost_cap_stage_usd: float = 0  # the same for one attempt of one stage
    context_window: int = 200_000  # tokens of the model's context, for the fill shown on a run
    context_fresh_pct: float = 70  # a stage session filled past this starts fresh next turn, from the dossier (AO-35)
    context_fresh_tokens: int = 120_000  # ... or past this many tokens, whichever comes first (AO-76; 0 = no cap)
    restart_wait_min: float = 10  # "Khởi động lại khi rảnh" waits this long for the runs in progress, then asks a person (AO-41)
    auto_pr: bool = True # stage pr of the code flows: the office pushes and opens the PR itself, the AI is woken only when needed
    workspace_keep_days: float = 14  # the worktree of a done / cancelled ticket is removed after this many days (0 = never)
    command_timeout_s: float = 900  # hard limit of one AI shell command; a project overrides it in its profile
    max_unattended_agent_messages: int = 8  # actor↔actor chat messages in a row before pausing for the user
    # A PEM file with the certificate authorities to trust for every outgoing connection (a company network that
    # inspects TLS). None = the operating system's certificate store. Verification is never switched off.
    ca_bundle: str | None = None
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    # Team copilot
    ai_name: str = "Minions"  # the single AI engineer every team works with
    ai_model: str | None = None  # None = default_model; "kiro" / "kiro:<id>" runs it on Kiro CLI
    ai_effort: str | None = None  # low | medium | high | xhigh | max (how hard the model thinks); None = its default
    learn_model: str = "haiku"  # the run after a ticket is done that proposes skills, memories and KB items (AO-78)
    # The model of a stage ("reviewer" for review and cross-check runs) over the team and ai_model, under the ticket's
    # choice; "" = follow the next level (AO-77 BR-1, BR-2). Settings › AI › Model theo stage.
    stage_models: dict[str, str] = {"reviewer": "claude-sonnet-5-5", "close": "claude-sonnet-5-5", "pr": "claude-sonnet-5-5"}
    jira_poll_s: float = 60  # Jira mirror interval in seconds (0 = off)
    stall_after_s: float = 900  # watchdog: a run with no event for this long is stalled (stages not listed below)
    stall_after_s_by_stage: dict[str, float] = {"understand": 600, "build": 900}
    slow_command_s: float = 300  # watchdog: one command running longer than this is reported as slow
    # The standard pack of documents (Doc Core): a folder with pack.yaml, or a name under <data_dir>/packs/. None =
    # the built-in pack. A unit's pack usually says `extends: default` and changes only what differs.
    doc_pack: str | None = None
    doc_sweep_s: float = 600  # how often approved documents are compared with the code they cite (0 = off)
    # The documents repository (services/docrepo.py): every document, ticket card and knowledge item as a Markdown file
    # in a git folder, kept in step both ways. None = off. A relative path is under data_dir.
    docs_repo: str | None = None
    docs_branch: str = "main"
    docs_remote: str | None = None  # a git URL or `KEY/repo`; None = the folder's own `origin` remote, if any
    docs_connection: str | None = None  # the code-host connection whose credential pushes and fetches `docs_remote`
    docs_scan_s: float = 5  # how often the folder is looked over for files changed outside the office (0 = only before a commit)
    docs_commit_s: float = 20  # quiet seconds after the last change before a commit (an approval commits at once)
    docs_pull_s: float = 120  # how often the remote is fetched (0 = only when a code host announces a push)
    index_sweep_s: float = 300  # how often the code index is brought up to the main branches in the background (0 = off)
    code_api_connections: list[str] = []  # code-host connections that must not be cloned: read through the API instead
    # Skills the AI wrote (services/skills.py): idle more than skill_stale_days = stale; idle more than
    # skill_archive_days = moved to the archive (never deleted, restorable). skill_archive_days 0 = never archive.
    skill_stale_days: int = 14
    skill_archive_days: int = 30
    ai_review: bool = True  # an independent reviewer session reads the diff before a build stage finishes
    # The office as a read-only MCP server at /mcp for developers' IDEs, each with a personal token (web/mcp_api.py).
    # Off unless asked for: it lets code and documents be read from outside the office's own runs.
    mcp_server: bool = False
    self_improve: SelfImprove = SelfImprove()
    environment: dict = {}  # what this machine can run (written by `minions doctor` / init)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "office.db"

    @property
    def workspaces_dir(self) -> Path:
        return self.data_dir / "ws"

    @property
    def runs_dir(self) -> Path:
        """Large run outputs (diffs, command output, check logs) referenced from run events."""
        return self.data_dir / "runs"

    @property
    def doc_pack_path(self) -> Path | None:
        if not self.doc_pack:
            return None
        direct = Path(self.doc_pack).expanduser()
        return direct if direct.is_absolute() or direct.exists() else self.data_dir / "packs" / self.doc_pack

    @property
    def docs_repo_path(self) -> Path | None:
        if not self.docs_repo:
            return None
        path = Path(self.docs_repo).expanduser()
        return path if path.is_absolute() else self.data_dir / path

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.yaml"


OLD_HOMES = (".mimions", ".actoroffice")  # the app's old names, newest first
OLD_HOME_ENV = "MIMIONS_HOME"


def default_home() -> Path:
    """$MINIONS_HOME (or the old $MIMIONS_HOME), else ~/.minions. The data of an old name (~/.mimions, ~/.actoroffice)
    moves there on first run; ~/.mimions is left as a link to the new folder, because the data holds absolute paths
    into it (ticket worktrees, sessions)."""
    for env in ("MINIONS_HOME", OLD_HOME_ENV):
        if os.environ.get(env):
            return Path(os.environ[env])
    home = Path.home() / ".minions"
    if home.exists():
        return home
    for name in OLD_HOMES:
        old = Path.home() / name
        if old.is_dir() and not old.is_symlink() and not _is_junction(old):
            old.rename(home)
            if name == OLD_HOMES[0]:
                _link(old, home)
            break
    return home


def _is_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)  # Python 3.12+
    return bool(is_junction and is_junction())


def _link(link: Path, target: Path) -> None:
    """`link` points at `target`: a junction on Windows (no admin right needed), else a symlink. Best effort."""
    try:
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
        else:
            link.symlink_to(target, target_is_directory=True)
    except (OSError, subprocess.SubprocessError):
        pass


def load_settings(data_dir: Path | None = None) -> Settings:
    home = (data_dir or default_home()).expanduser().resolve()
    values: dict = {}
    config = home / "config.yaml"
    if config.exists():
        values = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    values["data_dir"] = home
    return Settings.model_validate(values)


def write_default_config(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    if settings.config_path.exists():
        return
    data = settings.model_dump(mode="json", exclude={"data_dir"})
    settings.config_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
