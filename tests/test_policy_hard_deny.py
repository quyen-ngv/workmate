from __future__ import annotations

import pytest

from mimions.domain.org import Position, PositionPolicy
from mimions.security.policy import Decision, PolicyEngine, ToolCallContext


@pytest.fixture
def engine(tmp_path) -> PolicyEngine:
    return PolicyEngine(protected_dirs=[tmp_path / "appdata"])


@pytest.fixture
def allow_all(tmp_path) -> ToolCallContext:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    policy = PositionPolicy(exec_default="allow", bash_allow=["*"])
    return ToolCallContext(position=Position(id="p", name="dev", title="Dev", policy=policy), workspace=workspace.resolve())


@pytest.mark.parametrize(
    "command",
    [
        'ls tests | grep -iE "codeintel|code_tool|restart|supervis|registry|tool_meta|shutdown|index"',
        'rg "Stop-Computer" src',
        "grep -rn shutdown .",
        "timeout 10 grep -rn diskpart src",
        "grep -rn shutdown src 2>&1 | head -20",
    ],
)
def test_ac1_program_name_in_search_arguments_is_not_hard_denied(engine, allow_all, command):
    verdict = engine.decide("Bash", {"command": command}, allow_all)

    assert verdict.decision == Decision.ALLOW


def test_ac1_program_name_in_powershell_search_is_not_hard_denied(engine, allow_all):
    verdict = engine.decide("PowerShell", {"command": 'Select-String -Pattern "Restart-Computer" -Path src'}, allow_all)

    assert verdict.decision == Decision.ALLOW


@pytest.mark.parametrize(
    "command",
    [
        "shutdown /s /t 0",
        "sudo shutdown now",
        "timeout 5 shutdown -h",
        'bash -c "shutdown now"',
        "echo shutdown | sh",
        "echo shutdown | source /dev/stdin",
        'echo "shutdown now" | . /dev/stdin',
        'echo "shutdown -h now" | at now',
        'echo "shutdown -h now" > s.sh && chmod +x s.sh && ./s.sh',
        'echo "* * * * * shutdown -h now" | crontab -',
        'cmd /c "shutdown /r"',
        "reg add HKLM\\Software\\X",
        "ls; vssadmin delete shadows",
        "git -c core.pager=shutdown log",
        "rg --pre shutdown x src",
        "echo $(shutdown now)",
    ],
)
def test_ac2_running_a_harmful_program_is_hard_denied(engine, allow_all, command):
    verdict = engine.decide("Bash", {"command": command}, allow_all)

    assert verdict.decision == Decision.DENY


@pytest.mark.parametrize("command", ["Stop-Computer -Force", 'Get-Date; iex "Restart-Computer"'])
def test_ac2_running_a_harmful_cmdlet_in_powershell_is_hard_denied(engine, allow_all, command):
    verdict = engine.decide("PowerShell", {"command": command}, allow_all)

    assert verdict.decision == Decision.DENY


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("shutdown /s /t 0", "command matches a hard safety rule: shutdown"),
        ("reg delete HKCU\\Software\\X", "command matches a hard safety rule: reg add/delete"),
        ("rm -rf /", "command matches a hard safety rule: rm -r /"),
    ],
)
def test_ac3_hard_deny_reason_names_the_rule(engine, allow_all, command, reason):
    verdict = engine.decide("Bash", {"command": command}, allow_all)

    assert verdict.reason == reason


def test_ac2_program_rules_apply_without_a_workspace(engine):
    policy = PositionPolicy(exec_default="allow", bash_allow=["*"])
    context = ToolCallContext(position=Position(id="p", name="dev", title="Dev", policy=policy), workspace=None)

    verdict = engine.decide("Bash", {"command": "diskpart"}, context)

    assert verdict.decision == Decision.DENY
