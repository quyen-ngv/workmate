"""AO-101 AC-5: the real Claude CLI signed in with the office's Anthropic API key never shows the key to the commands
the AI runs. The fake Anthropic API of AO-98 (test_claude_token_cli.py) answers with a Bash call that prints the env."""

from __future__ import annotations

import secrets

from .test_claude_token_cli import ENV_PROMPT, _Office, office, pytestmark  # noqa: F401


def _fake_key() -> str:
    return f"khoa-gia-{secrets.token_hex(16)}"


async def test_ao101_ac5_bash_env_of_the_ai_does_not_show_the_api_key(office: _Office) -> None:  # noqa: F811
    key = _fake_key()
    office.login.save_api_key(key)

    await office.turn(ENV_PROMPT)

    results = office.tool_results()
    assert (any("PATH=" in body for body in results), any(key in body for body in results)) == (True, False)  # TC-15
