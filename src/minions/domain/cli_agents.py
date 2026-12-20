"""The coding-agent CLIs an actor can run on over the Agent Client Protocol (AO-70): one profile each, data only.

A model "<prefix>" or "<prefix>:<model>" runs on the CLI of that prefix; the prefixes are reserved, so a model provider
connection (AO-69) may never take one. Commands are those of agentclientprotocol.com and the Qwen Code docs (20/12/2026):
a CLI that changes a flag in a later version needs only its profile changed. docs/cli-runtimes.md compares them.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CliProfile:
    """How the office starts one CLI and checks it on this machine.

    `model_args` are added to the command with "{model}" replaced when a model is asked for; empty → the model is set on
    the session (`session/set_model`). `sign_in_check` is a whole command whose exit code 0 means signed in; empty → the
    CLI has no such command and the run starts (AO-70 Q3). `gates_tools` False: the CLI runs some tools itself without
    asking the office, so it starts with `sandbox_args` and the run says the tools are not gated (BR-4).
    """

    prefix: str
    name: str
    executable: str
    acp_args: tuple[str, ...]
    install: str
    sign_in: str
    # the address the CLI always calls, probed before a run and while its tickets wait for the network (AO-36); None
    # when the CLI calls whatever its own settings say (a provider, a local model): nothing to probe
    api: str | None = None
    sign_in_check: tuple[str, ...] = ()
    model_args: tuple[str, ...] = ()
    gates_tools: bool = True
    sandbox_args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()

    def model_argv(self, model: str) -> list[str]:
        """The flags that ask the CLI for `model` ([] when none is asked or the session sets it)."""
        if not model or not self.model_args:
            return []
        return [arg.replace("{model}", model) for arg in self.model_args]


KIRO = CliProfile(
    prefix="kiro",
    name="Kiro",
    executable="kiro-cli",
    acp_args=("acp", "--agent-engine=v3", "--auth-method=cli"),
    install="irm 'https://cli.kiro.dev/install.ps1' | iex",
    sign_in="kiro-cli login",
    api="https://q.us-east-1.amazonaws.com",
    sign_in_check=("kiro-cli", "whoami"),
)
CODEX = CliProfile(
    prefix="codex",
    name="Codex",
    executable="codex-acp",
    acp_args=(),
    install="npm install -g @openai/codex @zed-industries/codex-acp",
    sign_in="codex login",
    sign_in_check=("codex", "login", "status"),
    model_args=("-c", 'model="{model}"'),
    # Codex applies its own patches inside its sandbox: no permission request reaches the office for them
    gates_tools=False,
    sandbox_args=("-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="on-request"'),
)
GEMINI_CLI = CliProfile(
    prefix="gemini-cli",
    name="Gemini CLI",
    executable="gemini",
    acp_args=("--acp",),
    install="npm install -g @google/gemini-cli",
    sign_in="gemini rồi chọn Login with Google",
    model_args=("--model", "{model}"),
)
OPENCODE = CliProfile(
    prefix="opencode",
    name="opencode",
    executable="opencode",
    acp_args=("acp",),
    install="npm install -g opencode-ai",
    sign_in="opencode auth login",
    sign_in_check=("opencode", "auth", "list"),
    # opencode edits and runs commands without asking unless told to: every such tool asks, so the office's gate decides
    env=(("OPENCODE_PERMISSION", '{"edit":"ask","bash":"ask","webfetch":"ask"}'),),
)
QWEN_CODE = CliProfile(
    prefix="qwen-code",
    name="Qwen Code",
    executable="qwen",
    acp_args=("--acp",),
    install="npm install -g @qwen-code/qwen-code",
    sign_in="qwen rồi chọn Qwen OAuth",
    model_args=("--model", "{model}"),
)

# AO-101 (agentclientprotocol.com/overview/agents and each CLI's docs, 20/12/2026); none of them run on this machine yet
COPILOT = CliProfile(
    prefix="copilot",
    name="Copilot CLI",
    executable="copilot",
    acp_args=("--acp", "--stdio"),
    install="npm install -g @github/copilot",
    sign_in="copilot rồi gõ /login",
    api="https://api.githubcopilot.com",
    model_args=("--model", "{model}"),
)
GOOSE = CliProfile(
    prefix="goose",
    name="Goose",
    executable="goose",
    acp_args=("acp",),
    install="curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash",
    sign_in="goose configure",
    # goose runs tools without asking unless told to: in approve mode every tool asks, so the office's gate decides
    env=(("GOOSE_MODE", "approve"),),
)
KIMI_CLI = CliProfile(
    prefix="kimi-cli",
    name="Kimi CLI",
    executable="kimi",
    acp_args=("acp",),
    install="uv tool install kimi-cli",
    sign_in="kimi rồi gõ /login",
)
MISTRAL_VIBE = CliProfile(
    prefix="mistral-vibe",
    name="Mistral Vibe",
    executable="vibe-acp",
    acp_args=(),
    install="uv tool install mistral-vibe",
    sign_in="vibe --setup",
)

PROFILES: dict[str, CliProfile] = {p.prefix: p for p in (KIRO, CODEX, GEMINI_CLI, OPENCODE, QWEN_CODE, COPILOT, GOOSE, KIMI_CLI, MISTRAL_VIBE)}
RESERVED_PREFIXES = frozenset(PROFILES)


def profile_of(model: str | None) -> CliProfile | None:
    """The CLI a model runs on: its prefix (before the first ":", or the whole model) names one exactly; else None."""
    prefix = str(model or "").partition(":")[0]
    return PROFILES.get(prefix)


def profile_named(runtime: str) -> CliProfile | None:
    """The CLI of a runtime name as people read it ("Codex", "Kiro"…), None for Claude or a model provider."""
    return next((p for p in PROFILES.values() if p.name == runtime), None)


def cli_model(model: str | None) -> str:
    """The model asked of the CLI: what follows "<prefix>:" ("" for the CLI's default)."""
    return str(model or "").partition(":")[2]
