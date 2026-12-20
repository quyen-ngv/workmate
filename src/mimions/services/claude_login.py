"""The office's own Claude sign-in: a token made with `claude setup-token` (AO-98) or an Anthropic API key (AO-101),
used with a config folder of its own.

With either saved in <data>/secrets, every Claude run starts the CLI with CLAUDE_CONFIG_DIR=<data>/claude-config and
CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY, so the CLI never reads the machine owner's ~/.claude.json and its account
email stays out of the prompt. With both saved the key wins (AO-101 R-2). Without either the office runs as before.
Both are read again at each run (a new one needs no restart), registered with the redactor whenever they are read, and
never returned by the API.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from mimions.domain.runtime_api import KEY_SIGN_IN, TOKEN_SIGN_IN, sign_in_hint
from mimions.security.redact import Redactor

TOKEN_FILE = "claude_oauth_token"
API_KEY_FILE = "anthropic_api_key"
CONFIG_DIR = "claude-config"


class ClaudeLogin:
    def __init__(self, data_dir: Path, redact: Redactor) -> None:
        self.token_path = data_dir / "secrets" / TOKEN_FILE
        self.api_key_path = data_dir / "secrets" / API_KEY_FILE
        self.config_dir = data_dir / CONFIG_DIR
        self._redact = redact
        self._refused: str | None = None  # fingerprint of the token or key the CLI last refused

    def token(self) -> str | None:
        """The saved token, None when there is none (no file, or only blanks)."""
        return self._read(self.token_path)

    def api_key(self) -> str | None:
        """The saved Anthropic API key, None when there is none."""
        return self._read(self.api_key_path)

    def _read(self, path: Path) -> str | None:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        self._redact.register(value)
        return value or None

    def save(self, token: str) -> None:
        """Keep `token` for every run that starts from now on; a token refused before no longer holds runs back."""
        self._write(self.token_path, token, "token")

    def save_api_key(self, key: str) -> None:
        """Keep the API key for every run that starts from now on: it wins over a saved token."""
        self._write(self.api_key_path, key, "API key")

    def _write(self, path: Path, value: str, name: str) -> None:
        value = value.strip()
        if not value:
            raise ValueError(f"{name} is empty")
        self._redact.register(value)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
        self._refused = None

    def clear(self) -> None:
        """Forget the token: back to the API key if one is saved, else to the machine owner's own sign-in."""
        self.token_path.unlink(missing_ok=True)
        self._refused = None

    def clear_api_key(self) -> None:
        """Forget the API key: back to the token if one is saved, else to the machine owner's own sign-in."""
        self.api_key_path.unlink(missing_ok=True)
        self._refused = None

    def credential(self) -> str | None:
        """The key or token the office signs Claude in with (the key first), None when it uses the owner's sign-in."""
        return self.api_key() or self.token()

    def env(self) -> dict[str, str]:
        """What a Claude CLI process gets on top of its env: nothing without a token or key."""
        key = self.api_key()
        if key is not None:
            sign_in = {"ANTHROPIC_API_KEY": key}
        else:
            token = self.token()
            if token is None:
                return {}
            sign_in = {"CLAUDE_CODE_OAUTH_TOKEN": token}
        return {
            "CLAUDE_CONFIG_DIR": str(self.config_dir),
            **sign_in,
            # the CLI drops the token from the env of the commands the AI runs; this drops every credential too (CD-2)
            "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
        }

    def mark_refused(self) -> None:
        """The CLI refused the saved token or key: runs wait for a new one, they never fall back to ~/.claude (AO-98 R-5)."""
        credential = self.credential()
        self._refused = _fingerprint(credential) if credential is not None else None

    def refused(self) -> bool:
        """Whether the token or key in use is the one the CLI refused."""
        credential = self.credential()
        return credential is not None and self._refused == _fingerprint(credential)

    def sign_in_hint(self, runtime: str) -> str:
        """What a person does to sign `runtime` in again: a new key or token when the office signs Claude in with one."""
        if runtime.lower() == "claude":
            if self.api_key() is not None:
                return KEY_SIGN_IN
            if self.token() is not None:
                return TOKEN_SIGN_IN
        return sign_in_hint(runtime)


def _fingerprint(credential: str) -> str:
    return hashlib.sha256(credential.encode()).hexdigest()
