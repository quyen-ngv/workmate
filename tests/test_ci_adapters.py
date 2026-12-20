"""AO-26: CI of a commit through the code host adapters (GitHub, Bitbucket Cloud, Bitbucket Server). No network: every
adapter gets an `httpx.MockTransport`."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from minions.adapters.bitbucket_cloud import BitbucketCloud, BitbucketCloudConfig
from minions.adapters.bitbucket_server import BitbucketServer, BitbucketServerConfig
from minions.adapters.github import GitHub, GitHubConfig
from minions.ports.code import CiCheck, RepoRef

from .test_adapters_codehost import Fake, signed

SHA = "9f8e7d6c5b4a"
GH = "/repos/acme/payments"
PAYMENTS = RepoRef(slug="acme/payments")
LOG_HOST = "https://results.blob.test"
GH_TOKEN = "ghp_" + "c1D2" * 9  # built at run time: no token-shaped literal in the source


def github(fake: Fake) -> GitHub:
    return GitHub(GitHubConfig(org="acme", repos=["pay*"]), {"token": GH_TOKEN, "webhook_secret": "hook-secret"}, transport=fake.transport)


def check_run(number: int, name: str, conclusion: str | None, *, app: str = "github-actions", title: str = "") -> dict[str, Any]:
    return {
        "id": number,
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "html_url": f"https://github.com/acme/payments/runs/{number}",
        "output": {"title": title},
        "app": {"slug": app},
    }


def github_ci(runs: list[dict[str, Any]], statuses: list[dict[str, Any]] | None = None, **extra: Any) -> Fake:
    return Fake(
        {
            ("GET", f"{GH}/commits/{SHA}/check-runs"): {"total_count": len(runs), "check_runs": runs},
            ("GET", f"{GH}/commits/{SHA}/status"): {"state": "pending", "statuses": statuses or []},
            **extra,
        }
    )


def job_log(lines: list[str]) -> str:
    return "\n".join(f"2026-12-20T01:02:03.4567890Z {line}" for line in lines)


async def test_ac1_github_reads_check_runs_and_commit_statuses_of_the_commit() -> None:
    fake = github_ci(
        [check_run(11, "pytest", "failure", title="2 tests failed"), check_run(12, "ruff", "success"), check_run(13, "build", None)],
        [{"context": "ci/jenkins", "state": "error", "description": "Build #88 failed", "target_url": "https://jenkins.test/88"}],
    )

    checks = await github(fake).ci_checks(PAYMENTS, SHA)

    assert checks == [
        CiCheck(name="pytest", state="failed", description="2 tests failed", url="https://github.com/acme/payments/runs/11", ref="job:11"),
        CiCheck(name="ruff", state="passed", description="success", url="https://github.com/acme/payments/runs/12", ref="job:12"),
        CiCheck(name="build", state="running", description="", url="https://github.com/acme/payments/runs/13", ref="job:13"),
        CiCheck(name="ci/jenkins", state="failed", description="Build #88 failed", url="https://jenkins.test/88"),
    ]


async def test_ac1_github_pull_request_carries_its_head_commit() -> None:
    fake = Fake({("GET", f"{GH}/pulls/12"): {"number": 12, "state": "open", "head": {"ref": "t/pay-120", "sha": SHA}}})

    pull = await github(fake).pr_get(PAYMENTS, 12)

    assert pull.head_commit == SHA


async def test_ac1_github_errors_list_failure_annotations() -> None:
    notes = [
        {"path": "tests/test_refund.py", "start_line": 42, "annotation_level": "failure", "message": "AssertionError: 30 != 31"},
        {"path": "README.md", "start_line": 1, "annotation_level": "notice", "message": "just a notice"},
    ]
    fake = Fake({("GET", f"{GH}/check-runs/11/annotations"): notes})

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="lint", state="failed", ref="run:11"))

    assert errors == "tests/test_refund.py:42: AssertionError: 30 != 31"


async def test_ac2_github_actions_job_adds_the_error_lines_of_its_log() -> None:
    log = job_log(["Run pytest", "collected 120 items", "FAILED tests/test_refund.py::test_vip - AssertionError", "##[error]Process completed with exit code 1."])
    fake = Fake(
        {
            ("GET", f"{GH}/check-runs/11/annotations"): [],
            ("GET", f"{GH}/actions/jobs/11/logs"): httpx.Response(302, headers={"Location": f"{LOG_HOST}/logs/11?sig=abc"}),
            ("GET", "/logs/11"): httpx.Response(200, text=log),
        }
    )

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="pytest", state="failed", ref="job:11"))

    assert errors == "FAILED tests/test_refund.py::test_vip - AssertionError\n##[error]Process completed with exit code 1."


@pytest.mark.parametrize(("error_lines", "kept"), [(500, 200), (200, 200), (0, 0)])
async def test_ac2_github_job_log_keeps_at_most_200_error_lines(error_lines: int, kept: int) -> None:
    log = job_log([f"ERROR case {n}" for n in range(error_lines)] + ["ok line"] * 50)
    fake = Fake(
        {
            ("GET", f"{GH}/check-runs/11/annotations"): [],
            ("GET", f"{GH}/actions/jobs/11/logs"): httpx.Response(302, headers={"Location": f"{LOG_HOST}/logs/11"}),
            ("GET", "/logs/11"): httpx.Response(200, text=log),
        }
    )

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="pytest", state="failed", ref="job:11"))

    assert len(errors.splitlines()) == kept


async def test_ac2_github_last_error_lines_of_a_long_log_are_the_ones_kept() -> None:
    log = job_log([f"ERROR case {n}" for n in range(500)])
    fake = Fake(
        {
            ("GET", f"{GH}/check-runs/11/annotations"): [],
            ("GET", f"{GH}/actions/jobs/11/logs"): httpx.Response(302, headers={"Location": f"{LOG_HOST}/logs/11"}),
            ("GET", "/logs/11"): httpx.Response(200, text=log),
        }
    )

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="pytest", state="failed", ref="job:11"))

    assert errors.splitlines()[0] == "ERROR case 300"


async def test_ac2_github_log_link_is_fetched_without_the_token() -> None:
    fake = Fake(
        {
            ("GET", f"{GH}/check-runs/11/annotations"): [],
            ("GET", f"{GH}/actions/jobs/11/logs"): httpx.Response(302, headers={"Location": f"{LOG_HOST}/logs/11"}),
            ("GET", "/logs/11"): httpx.Response(200, text=job_log(["Error: boom"])),
        }
    )

    await github(fake).ci_errors(PAYMENTS, CiCheck(name="pytest", state="failed", ref="job:11"))

    log_request = next(r for r in fake.requests if r.url.host == "results.blob.test")
    assert "authorization" not in log_request.headers


async def test_ac2_github_check_of_another_app_has_no_log_part() -> None:
    notes = [{"path": "a.py", "start_line": 3, "annotation_level": "failure", "message": "E501 line too long"}]
    fake = Fake({("GET", f"{GH}/check-runs/11/annotations"): notes})

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="sonar", state="failed", ref="run:11"))

    assert (errors, [r.url.path for r in fake.requests]) == ("a.py:3: E501 line too long", [f"{GH}/check-runs/11/annotations"])


async def test_ac2_github_expired_job_log_leaves_only_the_annotations() -> None:
    notes = [{"path": "a.py", "start_line": 3, "annotation_level": "failure", "message": "boom"}]
    fake = Fake({("GET", f"{GH}/check-runs/11/annotations"): notes})  # the log route answers 404

    errors = await github(fake).ci_errors(PAYMENTS, CiCheck(name="pytest", state="failed", ref="job:11"))

    assert errors == "a.py:3: boom"


# ---- Bitbucket --------------------------------------------------------------------------------------------

BB = "/2.0/repositories/acme/payments"
BBS_BASE = "https://gits.acme.test"


def bitbucket(fake: Fake) -> BitbucketCloud:
    secret = {"email": "bot@acme.test", "token": "bb-tok", "webhook_secret": "hook-secret"}
    return BitbucketCloud(BitbucketCloudConfig(workspace="acme", repos=["payments"]), secret, transport=fake.transport)


def bitbucket_server(fake: Fake) -> BitbucketServer:
    config = BitbucketServerConfig(base_url=BBS_BASE, projects=["PAY"])
    return BitbucketServer(config, {"token": "bbs-token-0123456789abcdef", "webhook_secret": "hook-secret"}, transport=fake.transport)


def build(state: str, name: str = "Jenkins #88") -> dict[str, Any]:
    return {"key": "jenkins", "name": name, "state": state, "description": "2 tests failed", "url": "https://jenkins.test/88"}


async def test_ac3_bitbucket_cloud_reads_the_build_statuses_of_the_head_commit() -> None:
    fake = Fake(
        {
            ("GET", f"{BB}/pullrequests/7"): {"id": 7, "state": "OPEN", "source": {"branch": {"name": "t/pay"}, "commit": {"hash": SHA}}},
            ("GET", f"{BB}/commit/{SHA}/statuses"): {"values": [build("FAILED")]},
        }
    )
    adapter = bitbucket(fake)

    head = (await adapter.pr_get(PAYMENTS, 7)).head_commit
    checks = await adapter.ci_checks(PAYMENTS, head)

    assert checks == [CiCheck(name="Jenkins #88", state="failed", description="2 tests failed", url="https://jenkins.test/88")]


async def test_ac3_bitbucket_server_reads_the_build_statuses_of_the_latest_commit() -> None:
    pull = {"id": 12, "state": "OPEN", "fromRef": {"displayId": "t/pay", "latestCommit": SHA}, "toRef": {"displayId": "main"}}
    fake = Fake(
        {
            ("GET", "/rest/api/1.0/projects/PAY/repos/ledger/pull-requests/12"): pull,
            ("GET", f"/rest/build-status/1.0/commits/{SHA}"): {"values": [build("FAILED")], "isLastPage": True},
        }
    )
    adapter = bitbucket_server(fake)

    head = (await adapter.pr_get(RepoRef(slug="PAY/ledger"), 12)).head_commit
    checks = await adapter.ci_checks(RepoRef(slug="PAY/ledger"), head)

    assert checks == [CiCheck(name="Jenkins #88", state="failed", description="2 tests failed", url="https://jenkins.test/88")]


@pytest.mark.parametrize(("state", "expected"), [("SUCCESSFUL", "passed"), ("INPROGRESS", "running"), ("STOPPED", "failed"), ("FAILED", "failed")])
async def test_ac3_bitbucket_cloud_build_state(state: str, expected: str) -> None:
    fake = Fake({("GET", f"{BB}/commit/{SHA}/statuses"): {"values": [build(state)]}})

    checks = await bitbucket(fake).ci_checks(PAYMENTS, SHA)

    assert checks[0].state == expected


@pytest.mark.parametrize(("state", "expected"), [("SUCCESSFUL", "passed"), ("INPROGRESS", "running"), ("FAILED", "failed")])
async def test_ac3_bitbucket_server_build_state(state: str, expected: str) -> None:
    fake = Fake({("GET", f"/rest/build-status/1.0/commits/{SHA}"): {"values": [build(state)], "isLastPage": True}})

    checks = await bitbucket_server(fake).ci_checks(RepoRef(slug="PAY/ledger"), SHA)

    assert checks[0].state == expected


# ---- webhooks ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("check_run", {"action": "completed", "check_run": {"head_sha": SHA}}),
        ("check_suite", {"action": "completed", "check_suite": {"head_sha": SHA}}),
        ("status", {"sha": SHA, "state": "failure"}),
    ],
)
def test_ac10_github_ci_events_are_ci(event: str, payload: dict[str, Any]) -> None:
    body = json.dumps({**payload, "repository": {"full_name": "acme/payments"}}).encode()

    found = github(Fake()).verify_webhook({"X-GitHub-Event": event, "X-Hub-Signature-256": signed("hook-secret", body)}, body)

    assert (found.kind, found.repo, found.commit) == ("ci", "acme/payments", SHA)


@pytest.mark.parametrize("event", ["repo:commit_status_created", "repo:commit_status_updated"])
def test_ac10_bitbucket_commit_status_events_are_ci(event: str) -> None:
    body = json.dumps({"commit_status": {"state": "FAILED", "commit": {"hash": SHA}}, "repository": {"full_name": "acme/payments"}}).encode()

    found = bitbucket(Fake()).verify_webhook({"X-Event-Key": event, "X-Hub-Signature": signed("hook-secret", body)}, body)

    assert (found.kind, found.repo, found.commit) == ("ci", "acme/payments", SHA)


def test_ac10_github_check_run_with_a_wrong_signature_is_refused() -> None:
    body = json.dumps({"check_run": {"head_sha": SHA}}).encode()

    found = github(Fake()).verify_webhook({"X-GitHub-Event": "check_run", "X-Hub-Signature-256": signed("wrong", body)}, body)

    assert found is None


# ---- AO-39: the check and the branch of a CI event ------------------------------------------------------------


def github_event(event: str, payload: dict[str, Any]) -> Any:
    body = json.dumps({**payload, "repository": {"full_name": "acme/payments"}}).encode()
    return github(Fake()).verify_webhook({"X-GitHub-Event": event, "X-Hub-Signature-256": signed("hook-secret", body)}, body)


def check_run_event(status: str, conclusion: str | None, branch: str = "main") -> dict[str, Any]:
    run = {**check_run(11, "CI / test", conclusion), "status": status, "head_sha": SHA, "check_suite": {"head_branch": branch}}
    return {"action": "completed", "check_run": run}


def test_ao39_ac1_github_check_run_event_carries_the_check_and_its_branch() -> None:
    found = github_event("check_run", check_run_event("completed", "failure"))

    assert (found.kind, found.ref, found.commit) == ("ci", "main", SHA)
    assert found.check == CiCheck(name="CI / test", state="failed", description="failure", url="https://github.com/acme/payments/runs/11", ref="job:11")


@pytest.mark.parametrize(
    ("status", "conclusion", "expected"),
    [("completed", "success", "passed"), ("completed", "timed_out", "failed"), ("completed", "cancelled", "failed"), ("in_progress", None, "running")],
)
def test_ao39_ac1_github_check_run_state(status: str, conclusion: str | None, expected: str) -> None:
    found = github_event("check_run", check_run_event(status, conclusion))

    assert found.check.state == expected


def test_ao39_ac1_github_check_suite_event_has_no_check() -> None:
    found = github_event("check_suite", {"action": "completed", "check_suite": {"head_sha": SHA, "head_branch": "main"}})

    assert (found.kind, found.check) == ("ci", None)


def test_ao39_ac8_github_status_event_has_the_check_and_no_branch() -> None:
    payload = {"sha": SHA, "context": "ci/jenkins", "state": "failure", "description": "Build #88 failed", "target_url": "https://jenkins.test/88"}

    found = github_event("status", payload)

    assert (found.ref, found.commit) == ("", SHA)
    assert found.check == CiCheck(name="ci/jenkins", state="failed", description="Build #88 failed", url="https://jenkins.test/88")


def bitbucket_status_event(state: str) -> Any:
    status = {**build(state), "refname": "main", "commit": {"hash": SHA}}
    body = json.dumps({"commit_status": status, "repository": {"full_name": "acme/payments"}}).encode()
    return bitbucket(Fake()).verify_webhook({"X-Event-Key": "repo:commit_status_updated", "X-Hub-Signature": signed("hook-secret", body)}, body)


def test_ao39_ac2_bitbucket_commit_status_event_carries_the_build_and_its_branch() -> None:
    found = bitbucket_status_event("FAILED")

    assert (found.kind, found.ref, found.commit) == ("ci", "main", SHA)
    assert found.check == CiCheck(name="Jenkins #88", state="failed", description="2 tests failed", url="https://jenkins.test/88")


def test_ao39_ac3_bitbucket_commit_status_event_keys_the_build_by_its_key() -> None:
    found = bitbucket_status_event("FAILED")

    assert found.check_key == "jenkins"


def test_ao39_ac3_github_check_run_event_keys_the_check_by_its_name() -> None:
    found = github_event("check_run", check_run_event("completed", "failure"))

    assert found.check_key == ""


@pytest.mark.parametrize(("state", "expected"), [("SUCCESSFUL", "passed"), ("INPROGRESS", "running"), ("FAILED", "failed")])
def test_ao39_ac2_bitbucket_commit_status_event_state(state: str, expected: str) -> None:
    found = bitbucket_status_event(state)

    assert found.check.state == expected
