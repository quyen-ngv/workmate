"""The live Kiro tests (tests/test_kiro_live.py) stay out of the default run and skip on a machine without a logged-in
kiro-cli. Each test runs pytest on that file in this process, with kiro-cli replaced by a recorder."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from mimions.runtimes import kiro_acp

LIVE_TESTS = Path(__file__).parent / "test_kiro_live.py"


class InnerRun:
    """A pytest plugin that keeps what the inner run did with each test."""

    def __init__(self) -> None:
        self.outcomes: dict[str, str] = {}
        self.deselected = 0

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "call" or report.outcome != "passed":
            self.outcomes[report.nodeid.rsplit("::", 1)[-1]] = report.outcome

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.deselected += len(items)


class KiroCli:
    """Stands in for kiro-cli: where it is found and what `kiro-cli whoami` does; keeps every call."""

    def __init__(self, exe: str | None, whoami: subprocess.CompletedProcess[str] | Exception | None = None) -> None:
        self.exe = exe
        self.whoami = whoami
        self.calls: list[Any] = []

    def find(self) -> str | None:
        self.calls.append("find_kiro_cli")
        return self.exe

    def run(self, args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if isinstance(self.whoami, Exception):
            raise self.whoami
        assert self.whoami is not None
        return self.whoami


@pytest.fixture
def run_live_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def run(cli: KiroCli, *args: str) -> InnerRun:
        monkeypatch.setattr(kiro_acp, "find_kiro_cli", cli.find)
        monkeypatch.setattr(subprocess, "run", cli.run)
        inner = InnerRun()
        # the repo's conftest sets process-wide test state (seed.templates_dir); the live file does not need it
        pytest.main([str(LIVE_TESTS), "-n0", "--noconftest", "-p", "no:cacheprovider", "--basetemp", str(tmp_path / "inner"), "-q", *args], plugins=[inner])
        return inner

    return run


def test_ac7_default_run_deselects_every_live_test(run_live_file):
    cli = KiroCli("C:\\tools\\kiro-cli.exe", subprocess.CompletedProcess(["kiro-cli", "whoami"], 0, "Logged in as dev@example.com", ""))

    inner = run_live_file(cli)

    assert inner.deselected == 4
    assert inner.outcomes == {}
    assert cli.calls == []


def test_ac7_collecting_live_tests_starts_no_kiro_cli(run_live_file):
    cli = KiroCli("C:\\tools\\kiro-cli.exe", subprocess.CompletedProcess(["kiro-cli", "whoami"], 0, "Logged in as dev@example.com", ""))

    run_live_file(cli, "-m", "live", "--collect-only")

    assert cli.calls == []


def test_ac8_live_run_without_kiro_cli_skips_every_test(run_live_file):
    cli = KiroCli(None)

    inner = run_live_file(cli, "-m", "live")

    assert list(inner.outcomes.values()) == ["skipped", "skipped", "skipped", "skipped"]


@pytest.mark.parametrize(
    "whoami",
    [
        subprocess.CompletedProcess(["kiro-cli", "whoami"], 1, "", "error: not authenticated"),
        subprocess.CompletedProcess(["kiro-cli", "whoami"], 0, "Not logged in", ""),
    ],
    ids=["exit-code-1", "says-not-logged-in"],
)
def test_ac8_live_run_with_kiro_cli_logged_out_skips_every_test(run_live_file, whoami: subprocess.CompletedProcess[str]):
    cli = KiroCli("C:\\tools\\kiro-cli.exe", whoami)

    inner = run_live_file(cli, "-m", "live")

    assert list(inner.outcomes.values()) == ["skipped", "skipped", "skipped", "skipped"]


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["kiro-cli", "whoami"], 30), OSError("kiro-cli: permission denied")], ids=["timeout", "os-error"])
def test_ac8_live_run_when_whoami_cannot_answer_skips_every_test(run_live_file, failure: Exception):
    cli = KiroCli("C:\\tools\\kiro-cli.exe", failure)

    inner = run_live_file(cli, "-m", "live")

    assert list(inner.outcomes.values()) == ["skipped", "skipped", "skipped", "skipped"]


def test_ac8_live_run_asks_kiro_cli_whoami_once(run_live_file):
    cli = KiroCli("C:\\tools\\kiro-cli.exe", subprocess.CompletedProcess(["kiro-cli", "whoami"], 1, "", "not logged in"))

    run_live_file(cli, "-m", "live")

    assert cli.calls == ["find_kiro_cli", ["C:\\tools\\kiro-cli.exe", "whoami"]]
