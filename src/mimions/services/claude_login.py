"""The office's own Claude sign-in (AO-98): a token made with `claude setup-token`, used with a config folder of its own.

With a token saved in <data>/secrets, every Claude run starts the CLI with CLAUDE_CONFIG_DIR=<data>/claude-config and
CLAUDE_CODE_OAUTH_TOKEN, so the CLI never reads the machine owner's ~/.claude.json and its account email stays out of
the prompt. Without a token the office runs as before. The token is read again at each run (a new one needs no
restart), registered with the redactor whenever it is read, and never returned by the API.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from mimions.domain.runtime_api import TOKEN_SIGN_IN, sign_in_hint
from mimions.security.redact import Redactor

TOKEN_FILE = "claude_oauth_token"
CONFIG_DIR = "claude-config"


class ClaudeLogin:
    def __init__(self, data_dir: Path, redact: Redactor) -> None:
        self.token_path = data_dir / "secrets" / TOKEN_FILE
        self.config_dir = data_dir / CONFIG_DIR
        self._redact = redact
        self._refused: str | None = None  # fingerprint of the token the CLI last refused

    def token(self) -> str | None:
        """The saved token, None when there is none (no file, or only blanks)."""
        try:
            token = self.token_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        self._redact.register(token)
        return token or None

    def save(self, token: str) -> None:
        """Keep `token` for every run that starts from now on; a token refused before no longer holds runs back."""
        token = token.strip()
        if not token:
            raise ValueError("token is empty")
        self._redact.register(token)
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(token, encoding="utf-8")
        self._refused = None

    def clear(self) -> None:
        """Back to the machine owner's own sign-in."""
        self.token_path.unlink(missing_ok=True)
        self._refused = None

    def env(self) -> dict[str, str]:
        """What a Claude CLI process gets on top of its env: nothing without a token."""
        token = self.token()
        if token is None:
            return {}
        return {
            "CLAUDE_CONFIG_DIR": str(self.config_dir),
            "CLAUDE_CODE_OAUTH_TOKEN": token,
            # the CLI drops the token from the env of the commands the AI runs; this drops every credential too (CD-2)
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
        }

    def mark_refused(self) -> None:
        """The CLI refused the saved token: runs wait for a new one, they never fall back to ~/.claude (AO-98 R-5)."""
        token = self.token()
        self._refused = _fingerprint(token) if token is not None else None

    def refused(self) -> bool:
        """Whether the saved token is the one the CLI refused."""
        token = self.token()
        return token is not None and self._refused == _fingerprint(token)

    def sign_in_hint(self, runtime: str) -> str:
        """What a person does to sign `runtime` in again: a new token when the office signs Claude in with one."""
        if runtime.lower() == "claude" and self.token() is not None:
            return TOKEN_SIGN_IN
        return sign_in_hint(runtime)


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
