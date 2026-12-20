"""AO-37: a check whose verdict comes from the client's own tool (SonarQube, Jenkins, an MCP server…) through a shared
connection `use: http | mcp | command`, declared in the project profile under `external_checks` as the check
`ext:<name>`. The tools here are fakes in this process or small Python scripts: an httpx.MockTransport for http, a
stdio MCP server and a CLI that both answer with the file answer.json of their folder and write down what they got."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mimions.adapters import registry
from mimions.app import Office
from mimions.config import Settings
from mimions.domain.work import InteractionKind, TicketStatus
from mimions.ports.connection import ConnectionSpec
from mimions.services import external_checks
from mimions.services.checks import CheckResult, ProfileError, check_profile

from .fakes import FakeRuntime
from .seed import IDENT, copy_repo, git, seed_db
from .test_quality import build_ticket, repo_project

EXAMPLES = Path(__file__).resolve().parents[1] / "docs" / "examples" / "external-checks"
FAKE_CONNECTION_SECRET = "s3cr3t"
BRANCH = "t/ao-7-hoan-tien"
PR_URL = "https://github.com/acme/shop/pull/7"
RECOGNIZE = r"(?P<ref>SONAR-\d+)"
GATE_OK = {"projectStatus": {"status": "OK"}, "issues": []}

FAKE_MCP_SERVER = r"""
import json, pathlib, sys

root = pathlib.Path(__file__).parent


def send(message):
    sys.stdout.buffer.write((json.dumps(message) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


for raw in sys.stdin.buffer:
    if not raw.strip():
        continue
    message = json.loads(raw.decode("utf-8"))
    method, mid, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-quality", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "get_status", "description": "status", "inputSchema": {"type": "object"}}]}})
    elif method == "tools/call":
        with open(root / "calls.jsonl", "a", encoding="utf-8") as calls:
            calls.write(json.dumps(params.get("arguments") or {}) + "\n")
        text = (root / "answer.json").read_text(encoding="utf-8")
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": False}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}})
"""

FAKE_CLI = r"""
import json, pathlib, sys

root = pathlib.Path(__file__).parent
branch, commit, pr = sys.argv[2:5]
with open(root / "calls.jsonl", "a", encoding="utf-8") as calls:
    calls.write(json.dumps({"branch": branch, "commit": commit, "pr": pr}) + "\n")
sys.stdout.buffer.write((root / "answer.json").read_bytes())
"""


class FakeApi:
    """A tool with a REST API: answers every request with `answer` (a dict as JSON, or a whole response)."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Any = GATE_OK
        self.before: Any = None  # called with each request before it is answered
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.before is not None:
            self.before(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, httpx.Response) else httpx.Response(200, json=self.answer)


@dataclass
class Tool:
    """One fake tool behind one kind of connection, and the external check `ext:sonar` that asks it."""

    use: str
    folder: Path
    api: FakeApi
    connection: dict[str, Any]
    check: dict[str, Any]
    secret: dict[str, str] = field(default_factory=dict)

    def answer(self, data: Any) -> None:
        self.api.answer = data
        if isinstance(data, dict):  # a response or an error only the http fake gives
            (self.folder / "answer.json").write_text(json.dumps(data), encoding="utf-8")

    def seen(self) -> dict[str, str]:
        """{branch, commit, pr} the tool got in its last call."""
        if self.use == "http":
            return dict(self.api.requests[-1].url.params)
        lines = (self.folder / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        return json.loads(lines[-1])

    def calls(self) -> int:
        if self.use == "http":
            return len(self.api.requests)
        log = self.folder / "calls.jsonl"
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


READING = {"status_path": "$.projectStatus.status", "pass_values": ["OK"], "issues_path": "$.issues", "issue": {"message": "$.message", "file": "$.component", "line": "$.line", "url": "$.link"}}


def make_tool(use: str, folder: Path, api: FakeApi) -> Tool:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "mcp_server.py").write_text(FAKE_MCP_SERVER, encoding="utf-8")
    (folder / "cli.py").write_text(FAKE_CLI, encoding="utf-8")
    values = {"branch": "{branch}", "commit": "{commit}", "pr": "{pr}"}
    if use == "http":
        connection = {"base_url": "https://sonar.acme.test/api", "auth": "bearer", "recognize": [RECOGNIZE], "fetch": {"path": "/issues/{ref}"}}
        call: dict[str, Any] = {"request": {"path": "/qualitygates/project_status", "query": values}}
        secret = {"token": FAKE_CONNECTION_SECRET}
    elif use == "mcp":
        connection = {"server": {"type": "stdio", "command": sys.executable, "args": [str(folder / "mcp_server.py")]}, "timeout_s": 30}
        call = {"tool": "get_status", "args": values}
        secret = {}
    else:
        connection = {"recognize": [RECOGNIZE], "fetch": [sys.executable, str(folder / "cli.py"), "cat", "{ref}"], "cwd": str(folder), "timeout_s": 30}
        call = {"argv": [sys.executable, str(folder / "cli.py"), "status", "{branch}", "{commit}", "{pr}"]}
        secret = {}
    tool = Tool(use, folder, api, connection, {"name": "sonar", "connection": "sonar", **call, **READING}, secret)
    tool.answer(GATE_OK)
    return tool


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeApi:
    """Every http connection the office builds talks to this fake API, and retries at once."""
    fake = FakeApi()
    real = registry.build

    def build(spec: ConnectionSpec, secret: dict[str, str], **kwargs: Any) -> Any:
        if spec.use != "http":
            return real(spec, secret, **kwargs)
        adapter = real(spec, secret, transport=fake.transport)
        adapter.http.sleep = _no_sleep
        return adapter

    monkeypatch.setattr(registry, "build", build)
    return fake


@pytest.fixture
async def office(tmp_path: Path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05, ai_review=False, check_round_limit=0, auto_pr=False), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


async def connect(office: Office, tool: Tool, *, enabled: bool = True) -> None:
    await office.connections.save(ConnectionSpec(id="sonar", use=tool.use, config=tool.connection, enabled=enabled), secret=tool.secret)


async def project_ticket(office: Office, tmp_path: Path, checks: list[dict[str, Any]], *, profile: dict[str, Any] | None = None) -> tuple[int, Path]:
    """A code ticket at stage build on branch BRANCH with PR #7, its project declaring `checks`."""
    project = await repo_project(office, tmp_path, profile={**(profile or {}), "external_checks": checks})
    ticket_id = await build_ticket(office, project)
    repo = Path(project.path)
    git(repo, "checkout", "-q", "-b", BRANCH)
    await office.db.execute("UPDATE tickets SET pr_url = ? WHERE id = ?", (PR_URL, ticket_id))
    return ticket_id, repo


async def run(office: Office, ticket_id: int, workspace: Path | None, *check_ids: str, run_id: str | None = None) -> list[CheckResult]:
    ticket = await office.tickets.get(ticket_id)
    stage = (await office.stages.template_of(ticket)).stage(ticket.stage or "")
    srun = await office.stages.ensure_run(ticket)
    return await office.stages.checks.run(ticket, stage, srun, workspace=workspace, run_id=run_id, only=list(check_ids))


async def one(office: Office, ticket_id: int, workspace: Path | None, check_id: str = "ext:sonar", run_id: str | None = None) -> CheckResult:
    [result] = await run(office, ticket_id, workspace, check_id, run_id=run_id)
    return result


async def ai_run(office: Office, ticket_id: int) -> str:
    run_id = f"r-ext-{ticket_id}"
    await office.db.execute(
        "INSERT OR IGNORE INTO runs(id, actor_id, kind, ticket_id, status, started_at, finished_at) VALUES (?, ?, 'ticket', ?, 'succeeded', ?, ?)",
        (run_id, (await office.ensure_ai()).id, ticket_id, "2026-12-19T00:00:00Z", "2026-12-19T00:01:00Z"),
    )
    return run_id


def failing(count: int, *, message: str = "Remove this unused import") -> dict[str, Any]:
    issues = [{"message": f"{message} {n}", "component": f"src/app/m{n}.py", "line": n, "link": f"https://sonar.acme.test/issue/{n}"} for n in range(1, count + 1)]
    return {"projectStatus": {"status": "ERROR"}, "issues": issues}


# ---- AC-1: the tool's status decides -----------------------------------------------------------------------------------


@pytest.mark.parametrize("use", ["http", "mcp", "command"])
async def test_ac1_tool_says_ok_check_passes(office: Office, api: FakeApi, tmp_path: Path, use: str) -> None:
    tool = make_tool(use, tmp_path / "tool", api)
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert (result.id, result.status, result.summary) == ("ext:sonar", "passed", "sonar: OK")


async def test_ac1_no_status_at_the_path_fails_naming_the_path(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer({"projectStatus": {}})
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert result.status == "failed"
    assert "không thấy trạng thái tại $.projectStatus.status" in result.summary


# ---- AC-2: the issues reach the AI -------------------------------------------------------------------------------------


async def test_ac2_three_issues_reach_the_ai_with_message_file_line_and_link(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(failing(3))
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert result.status == "failed"
    assert result.data["issues"][1] == {"message": "Remove this unused import 2", "file": "src/app/m2.py", "line": "2", "url": "https://sonar.acme.test/issue/2"}
    assert result.detail == (
        "- src/app/m1.py:1 Remove this unused import 1 (https://sonar.acme.test/issue/1)\n"
        "- src/app/m2.py:2 Remove this unused import 2 (https://sonar.acme.test/issue/2)\n"
        "- src/app/m3.py:3 Remove this unused import 3 (https://sonar.acme.test/issue/3)"
    )


async def test_ac2_failed_without_issues_says_the_tool_gave_none(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer({"projectStatus": {"status": "ERROR"}, "issues": []})
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert (result.status, result.detail) == ("failed", "công cụ không trả lỗi chi tiết")


async def test_ac2_stage_complete_hands_the_issues_to_the_ai(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(failing(3))
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    out = await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="Mở PR", workspace=None)

    [sent] = [f for f in out["failed"] if f["id"] == "ext:sonar"]
    assert sent["detail"].count("Remove this unused import") == 3


# ---- AC-3: at most 20 issues in 4000 characters ------------------------------------------------------------------------


def _issues(count: int, message: str = "Biến không dùng") -> list[dict[str, str]]:
    return [{"message": f"{message} {n}", "file": f"src/m{n}.py", "line": str(n), "url": ""} for n in range(1, count + 1)]


def test_ac3_five_short_issues_are_all_sent() -> None:
    text = external_checks.render(_issues(5))

    assert text.splitlines() == [f"- src/m{n}.py:{n} Biến không dùng {n}" for n in range(1, 6)]


def test_ac3_twenty_issues_are_all_sent_without_a_rest_line() -> None:
    lines = external_checks.render(_issues(20)).splitlines()

    assert (len(lines), lines[-1]) == (20, "- src/m20.py:20 Biến không dùng 20")


def test_ac3_twenty_one_issues_send_twenty_and_say_one_is_left() -> None:
    lines = external_checks.render(_issues(21)).splitlines()

    assert (len(lines), lines[-1]) == (21, "còn 1 lỗi")


def test_ac3_fifty_long_issues_fit_4000_characters_with_twenty_shown() -> None:
    text = external_checks.render(_issues(50, message="Hàm quá dài " * 60))

    lines = text.splitlines()
    assert len(text) <= 4000
    assert (len(lines), lines[-1]) == (21, "còn 30 lỗi")


# ---- AC-4: a connection that is not there ------------------------------------------------------------------------------


async def test_ac4_missing_connection_skips_naming_it(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert (result.status, result.summary) == ("skipped", "kết nối «sonar» chưa được cấu hình (hoặc đang tắt)")
    assert api.requests == []


async def test_ac4_disabled_connection_skips_until_enabled_again(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    await connect(office, tool, enabled=False)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    off = await one(office, ticket_id, repo)

    await connect(office, tool, enabled=True)
    on = await one(office, ticket_id, repo)

    assert (off.status, on.status) == ("skipped", "passed")


# ---- AC-5: branch, commit and PR reach the tool ------------------------------------------------------------------------


@pytest.mark.parametrize("use", ["http", "mcp", "command"])
async def test_ac5_tool_gets_branch_commit_and_pr(office: Office, api: FakeApi, tmp_path: Path, use: str) -> None:
    tool = make_tool(use, tmp_path / "tool", api)
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    head = git(repo, "rev-parse", "HEAD")

    await one(office, ticket_id, repo)

    assert tool.seen() == {"branch": BRANCH, "commit": head, "pr": "7"}


async def test_ac5_branch_in_a_path_stays_one_encoded_segment(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["request"] = {"path": "/job/shop/job/{branch}/lastBuild/api/json"}
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    git(repo, "checkout", "-q", "-b", "feature/hoan-tien")

    await one(office, ticket_id, repo)

    assert api.requests[-1].url.raw_path.decode() == "/api/job/shop/job/feature%2Fhoan-tien/lastBuild/api/json"


# ---- AC-6: the connection's secret never shows -------------------------------------------------------------------------


async def test_ac6_secret_echoed_by_the_tool_is_hidden_from_ai_output_and_log(office: Office, api: FakeApi, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(failing(2, message=f"token {FAKE_CONNECTION_SECRET} is old"))
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    run_id = await ai_run(office, ticket_id)

    result = await one(office, ticket_id, repo, run_id=run_id)

    saved = (office.settings.runs_dir / run_id / result.output_ref).read_text(encoding="utf-8")
    assert result.status == "failed"
    assert FAKE_CONNECTION_SECRET not in json.dumps(result.model_dump(), ensure_ascii=False)
    assert FAKE_CONNECTION_SECRET not in saved
    assert FAKE_CONNECTION_SECRET not in caplog.text


async def test_ac6_secret_in_a_refusal_is_hidden_from_the_reason_and_the_card(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(httpx.Response(401, text=f"bad credentials: Bearer {FAKE_CONNECTION_SECRET}"))
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    out = await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="Mở PR", workspace=None)

    cards = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.WAIVE_CHECK]
    assert out["tool_failed"] == ["ext:sonar"]
    assert FAKE_CONNECTION_SECRET not in json.dumps(out, ensure_ascii=False)
    assert FAKE_CONNECTION_SECRET not in json.dumps([c.payload for c in cards], ensure_ascii=False)


# ---- AC-7: a tool that cannot answer is a person's, not the AI's --------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(503, text="maintenance"), httpx.ReadTimeout("timed out"), httpx.ConnectError("connection refused")],
    ids=["http-503", "timeout", "no-connection"],
)
async def test_ac7_tool_that_cannot_answer_fails_as_a_tool_error(office: Office, api: FakeApi, tmp_path: Path, answer: Any) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(answer)
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])

    result = await one(office, ticket_id, repo)

    assert result.status == "failed"
    assert result.data[external_checks.TOOL_ERROR] is True
    assert result.summary.startswith("công cụ của sonar không trả lời được:")


async def test_ac7_stage_complete_opens_a_card_and_gives_the_ai_nothing_to_fix(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(httpx.Response(503, text="maintenance"))
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    out = await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="Mở PR", workspace=None)

    [card] = [i for i in await office.interactions.pending(ticket_id=ticket_id) if i.kind == InteractionKind.WAIVE_CHECK]
    assert (out["failed"], out["tool_failed"], out["waive_requested"]) == ([], ["ext:sonar"], ["ext:sonar"])
    assert card.payload["check"] == "ext:sonar"
    assert card.payload["reason"].startswith("Office tạo thẻ, AI không được giao sửa: công cụ của sonar không trả lời được")
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW


async def test_ac7_office_run_pr_stage_does_not_wake_the_ai_for_a_tool_error(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.answer(httpx.Response(503, text="maintenance"))
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])
    ticket = await office.tickets.get(ticket_id)
    workspace = copy_repo(office.settings.workspaces_dir / ticket.key)
    git(workspace, "checkout", "-q", "-b", BRANCH)
    (workspace / "refund.py").write_text("LIMIT = 5\n", encoding="utf-8")
    git(workspace, "add", "-A")
    git(workspace, *IDENT, "commit", "-q", "-m", "Add refund limit")
    await office.tickets.put_document(ticket_id, "pr-description", "Thêm hạn mức hoàn tiền\n\nVì sao: x", author="Mimions", base_revision=None)
    await office.tickets.assign(ticket_id, (await office.ensure_ai()).id, by="user")
    await office.db.execute("UPDATE tickets SET stage = 'pr', pr_url = NULL WHERE id = ?", (ticket_id,))
    wakes_before = (await office.db.fetchone("SELECT COUNT(*) AS n FROM wake_requests WHERE ticket_id = ?", (ticket_id,)))["n"]

    await office.stages._auto_pr(ticket_id)

    wakes_after = (await office.db.fetchone("SELECT COUNT(*) AS n FROM wake_requests WHERE ticket_id = ?", (ticket_id,)))["n"]
    assert (await office.tickets.get(ticket_id)).status == TicketStatus.IN_REVIEW
    assert wakes_after == wakes_before


# ---- AC-8 / AC-9: replacing the office's checks ------------------------------------------------------------------------


PASSING_TEST = {"test": [sys.executable, "-c", "print('1 passed')"]}


async def test_ac8_configured_tool_replaces_repo_test_and_review_clean(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["replaces"] = ["repo:test", "review_clean"]
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check], profile=PASSING_TEST)

    results = await run(office, ticket_id, repo, "repo:test", "review_clean", "ext:sonar")

    assert [(r.id, r.status, r.summary) for r in results[:2]] == [("repo:test", "skipped", "thay bằng ext:sonar"), ("review_clean", "skipped", "thay bằng ext:sonar")]


async def test_ac8_replacing_a_check_the_stage_lacks_leaves_the_others(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["replaces"] = ["repo:e2e"]
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check], profile=PASSING_TEST)

    [result] = await run(office, ticket_id, repo, "repo:test")

    assert (result.id, result.status) == ("repo:test", "passed")


async def test_ac9_tool_not_configured_leaves_repo_test_running(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["replaces"] = ["repo:test", "review_clean"]
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check], profile=PASSING_TEST)

    [result] = await run(office, ticket_id, repo, "repo:test")

    assert result.status == "passed"
    assert result.summary.startswith("1 lệnh chạy thành công")


async def test_ac9_removed_connection_brings_repo_test_back(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["replaces"] = ["repo:test"]
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check], profile=PASSING_TEST)
    [replaced] = await run(office, ticket_id, repo, "repo:test")

    await office.connections.remove("sonar")
    [after] = await run(office, ticket_id, repo, "repo:test")

    assert replaced.summary == "thay bằng ext:sonar"
    assert after.summary.startswith("1 lệnh chạy thành công")


# ---- AC-10 / AC-11: which stage asks ---------------------------------------------------------------------------------


async def test_ac10_check_without_stage_does_not_run_at_build(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])

    out = await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="xong", workspace=None)

    assert "ext:sonar" not in [c["id"] for c in out["checks"]]
    assert api.requests == []


async def test_ac10_check_without_stage_runs_at_pr(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    await connect(office, tool)
    ticket_id, _repo = await project_ticket(office, tmp_path, [tool.check])
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    out = await office.stages.complete(ticket_id, run_id=await ai_run(office, ticket_id), summary="Mở PR", workspace=None)

    assert [(c["id"], c["status"]) for c in out["checks"] if c["id"] == "ext:sonar"] == [("ext:sonar", "passed")]


async def test_ac11_build_stage_check_pushes_the_branch_before_asking(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["stage"] = "build"
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    on_remote: list[str] = []
    api.before = lambda _request: on_remote.append(git(remote, "rev-parse", f"refs/heads/{BRANCH}"))

    result = await one(office, ticket_id, repo)

    assert result.status == "passed"
    assert on_remote == [git(repo, "rev-parse", "HEAD")]


async def test_ac11_push_that_fails_is_a_tool_error_and_the_tool_is_not_asked(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["stage"] = "build"
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    git(repo, "remote", "add", "origin", str(tmp_path / "no-such-remote.git"))

    result = await one(office, ticket_id, repo)

    assert (result.status, result.data[external_checks.TOOL_ERROR]) == ("failed", True)
    assert "office không push được nhánh trước khi hỏi" in result.summary
    assert api.requests == []


async def test_ac11_code_host_that_cannot_push_is_a_tool_error(office: Office, api: FakeApi, tmp_path: Path) -> None:
    tool = make_tool("http", tmp_path / "tool", api)
    tool.check["stage"] = "build"
    await connect(office, tool)
    ticket_id, repo = await project_ticket(office, tmp_path, [tool.check])
    ticket = await office.tickets.get(ticket_id)
    await office.db.execute(
        "UPDATE projects SET config_json = json_set(config_json, '$.code_connection', 'gitlab-readonly', '$.repo_url', 'acme/shop') WHERE id = ?",
        (ticket.project_id,),
    )

    result = await one(office, ticket_id, repo)

    assert (result.status, result.data[external_checks.TOOL_ERROR]) == ("failed", True)
    assert "gitlab-readonly" in result.summary
    assert api.requests == []


# ---- AC-12: a profile that cannot work is refused when saved -----------------------------------------------------------


def _profile(**changes: Any) -> dict[str, Any]:
    check = {"name": "sonar", "connection": "sonar", "request": {"path": "/qualitygates/project_status"}, "status_path": "$.projectStatus.status", "pass_values": ["OK"]}
    return {"external_checks": [{**check, **changes}]}


def test_ac12_the_three_examples_are_valid_profiles() -> None:
    checks = [c for path in sorted(EXAMPLES.glob("*.json")) for c in json.loads(path.read_text(encoding="utf-8"))["external_checks"]]

    check_profile({"external_checks": checks})

    assert [c["name"] for c in checks] == ["jenkins-build", "jenkins", "quality", "sonar-gate", "sonar-issues"]


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"staus_path": "$.status"}, "staus_path"),
        ({"status_path": "a..b["}, "status_path"),
        ({"request": {"path": "/x", "headers": {"Authorization": "Bearer abc"}}}, "request.headers"),
        ({"argv": ["sonar-check", "{commit}"]}, "khai đúng một trong request / tool / argv"),
    ],
    ids=["unknown-key", "bad-path", "plain-authorization", "two-calls"],
)
def test_ac12_bad_external_check_is_refused_with_422_naming_the_place(changes: dict[str, Any], named: str) -> None:
    with pytest.raises(ProfileError) as refused:
        check_profile(_profile(**changes))

    assert refused.value.code == 422
    assert named in str(refused.value)


async def test_ac12_saving_a_bad_profile_keeps_the_old_one(office: Office, tmp_path: Path) -> None:
    project = await repo_project(office, tmp_path, profile=_profile())

    with pytest.raises(ProfileError):
        await office.projects.configure(project.id, profile=_profile(staus_path="$.status"))

    assert (await office.projects.get(project.id)).profile == _profile()


# ---- AC-13: the examples work ------------------------------------------------------------------------------------------


def example(name: str) -> dict[str, Any]:
    return json.loads((EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))


async def example_ticket(office: Office, tmp_path: Path, name: str, secret: dict[str, str], connection: dict[str, Any] | None = None) -> tuple[int, Path, list[str]]:
    sample = example(name)
    spec = sample["connection"]
    await office.connections.save(ConnectionSpec(id=spec["id"], use=spec["use"], config=connection or spec["config"]), secret=secret)
    ticket_id, repo = await project_ticket(office, tmp_path, sample["external_checks"])
    return ticket_id, repo, [f"ext:{c['name']}" for c in sample["external_checks"]]


@pytest.mark.parametrize(
    ("gate", "issues", "expected"),
    [({"projectStatus": {"status": "OK"}}, {"total": 0, "issues": []}, ["passed", "passed"]),
     ({"projectStatus": {"status": "ERROR"}}, {"total": 2, "issues": [{"message": "Bug", "component": "shop:src/a.py", "line": 3}] * 2}, ["failed", "failed"])],
    ids=["gate-ok", "gate-error"],
)  # fmt: skip
async def test_ac13_sonarqube_example(office: Office, api: FakeApi, tmp_path: Path, gate: dict, issues: dict, expected: list[str]) -> None:
    api.answer = httpx.Response(200)  # replaced below by path
    api.before = lambda request: setattr(api, "answer", gate if request.url.path.endswith("project_status") else issues)
    ticket_id, repo, ids = await example_ticket(office, tmp_path, "sonarqube", {"token": FAKE_CONNECTION_SECRET})
    await office.db.execute("UPDATE tickets SET stage = 'pr' WHERE id = ?", (ticket_id,))

    results = await run(office, ticket_id, repo, *ids)

    assert [r.status for r in results] == expected


@pytest.mark.parametrize(("build", "expected"), [("SUCCESS", "passed"), ("FAILURE", "failed")])
async def test_ac13_jenkins_example(office: Office, api: FakeApi, tmp_path: Path, build: str, expected: str) -> None:
    api.answer = {"result": build, "url": "https://jenkins.acme.example/job/acme-shop/job/x/12/"}
    ticket_id, repo, ids = await example_ticket(office, tmp_path, "jenkins", {"username": "bot", "password": "api-token-1"})

    results = await run(office, ticket_id, repo, *ids)

    assert [r.status for r in results] == [expected]


@pytest.mark.parametrize(("state", "expected"), [("passed", "passed"), ("failed", "failed")])
async def test_ac13_mcp_example(office: Office, api: FakeApi, tmp_path: Path, state: str, expected: str) -> None:
    tool = make_tool("mcp", tmp_path / "tool", api)
    tool.answer({"state": state, "problems": [{"text": "Thiếu test", "path": "src/a.py", "line": 1, "link": ""}]})
    connection = {**example("mcp")["connection"]["config"], "server": tool.connection["server"]}
    ticket_id, repo, ids = await example_ticket(office, tmp_path, "mcp", {"token": FAKE_CONNECTION_SECRET}, connection)

    results = await run(office, ticket_id, repo, *ids)

    assert [r.status for r in results] == [expected]
