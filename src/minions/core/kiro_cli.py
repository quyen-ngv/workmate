"""Where kiro-cli is installed on this machine: shared by the Kiro runtime and the checks services run (AO-49)."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def find_kiro_cli() -> str | None:
    found = shutil.which("kiro-cli")
    if found:
        return found
    candidates = [Path.home() / ".local" / "bin" / "kiro-cli"]
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        local = Path(os.environ["LOCALAPPDATA"])
        candidates += [local / "Programs" / "kiro-cli" / "kiro-cli.exe", local / "Kiro-Cli" / "kiro-cli.exe"]
    return next((str(p) for p in candidates if p.is_file()), None)
