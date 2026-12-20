"""Where a coding-agent CLI is installed on this machine (AO-70): shared by its runtime and the check before a run."""

from __future__ import annotations

import shutil

from minions.core.kiro_cli import find_kiro_cli
from minions.domain.cli_agents import KIRO, CliProfile


def find_cli(profile: CliProfile, configured: str | None = None) -> str | None:
    """The CLI's executable: the path set in config.yaml, else the one on PATH (Kiro: its install folders too), else None."""
    if configured:
        return configured
    if profile == KIRO:
        return find_kiro_cli()
    return shutil.which(profile.executable)
