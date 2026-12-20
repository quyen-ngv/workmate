"""AO-34: rules scoped to file paths (spec.files). A guideline with globs is listed by one line in the system prompt
(Claude) and given to the AI after its first Read/Edit/Write of a matching file in a run; a check with globs runs only
when the change has a matching file."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.ids import new_id
from mimions.domain.rules import Rule, RuleKind, RuleStatus
from mimions.domain.run import Run, RunKind, TurnResult, TurnStatus
from mimions.domain.work import ProjectAccess
from mimions.engine.gate import OfficeGate
from mimions.services.rules import inline_scoped

from .fakes import FakeRuntime, TurnCtx
from .seed import person, seed_db
from .test_on_edit import FAIL, AllowGate, gate_with
from .test_web import HEADERS, client, login  # noqa: F401  (fixture re-export)

PY = sys.executable
WEB_TITLE = "Handler web trả lỗi JSON chuẩn"
WEB_BODY = "Mọi handler trong src/web trả lỗi dạng {\"error\": {\"code\", \"message\"}}, không trả HTML."
API_TITLE = "API web ghi log theo request id"
API_BODY = "Handler web ghi log kèm X-Request-ID của request."
MARK = "import pathlib; pathlib.Path('ran.txt').write_text('ran', encoding='utf-8')"


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(scripts=[])


@pytest.fixture
async def office(tmp_path, runtime) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=runtime)
    seed_db(o.settings.db_path)
    await o.open()
    await o.start_notifier()
    yield o
    await o.close()


@pytest.fixture
async def team(office: Office) -> Any:
    return await office.teams.create_team("Billing")


async def add_guideline(
    office: Office, *, spec: dict[str, Any] | None = None, title: str = WEB_TITLE, body: str = WEB_BODY, stage: str = "any", scope: str = "global", activate: bool = True
) -> Rule:
    return await office.rules.propose(title=title, body=body, kind="guideline", spec=spec or {}, stage=stage, scope=scope, by="user", activate=activate)


async def stage_system_prompt(office: Office, runtime: FakeRuntime, team: Any) -> str:
    """The system prompt of the first stage turn of a new ticket of the team."""
    ticket = await office.tickets.create("Trang thanh toán", description="x")

    async def work(ctx: TurnCtx) -> TurnResult:
        return TurnResult(status=TurnStatus.COMPLETED, session_id=f"s-{ctx.spec.run_id}")

    runtime.scripts.append(work)
    await office.stages.start(ticket.id, template="code", by="user", team_id=team.id, owner_user_id=person("Lan").id)
    await office.scheduler.wait_idle(timeout=20)
    return runtime.specs[0].system_prompt


def web_rule(rule_id: str = "R-1", title: str = WEB_TITLE, body: str = WEB_BODY, files: list[str] | None = None) -> Rule:
    return Rule(id=rule_id, title=title, kind=RuleKind.GUIDELINE, status=RuleStatus.ACTIVE, body=body, spec={"files": files or ["src/web/**"]})


async def gate_given(office: Office, tmp_path: Path, rules: list[Rule], profile: dict[str, Any] | None = None) -> tuple[OfficeGate, Path]:
    gate, folder = await gate_with(office, tmp_path, profile)
    gate.scoped_rules = rules
    return gate, folder


async def next_run_gate(office: Office, gate: OfficeGate) -> OfficeGate:
    """A gate of a new run on the same ticket."""
    run_id = new_id("run")
    await office.runs.start(Run(id=run_id, actor_id=gate.actor.id, kind=RunKind.TICKET, ticket_id=gate.ticket_id))
    later = AllowGate(office, gate.actor, gate.position, run_id, gate.workspace, ticket_id=gate.ticket_id, ticket_key=gate.ticket_key)
    later.scoped_rules = gate.scoped_rules
    return later


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


def git_repo(tmp_path: Path) -> Path:
    """A repository on branch t/x, one commit ahead of nothing on main."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "checkout", "-q", "-b", "t/x")
    return repo


async def run_rule_check(office: Office, rule: Rule, workspace: Path) -> Any:
    ticket = await office.tickets.create("Migration", description="x")
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))
    ticket = await office.tickets.get(ticket.id)
    stage = await office.stages.stage_def(ticket)
    srun = await office.stages.ensure_run(ticket)
    [result] = await office.stages.checks.run(ticket, stage, srun, workspace=workspace, run_id=None, only=[f"rule:{rule.id}"])
    return result


async def add_check(office: Office, spec: dict[str, Any]) -> Rule:
    return await office.rules.propose(title="Migration phải chạy được", body="", kind="check", spec=spec, by="user", activate=True)


# ---- AC-1, AC-2: Claude gets one index line, not the body ------------------------------------------------------


async def test_ac1_claude_system_prompt_has_no_body_of_a_path_rule(office, runtime, team):
    await add_guideline(office, spec={"files": ["src/web/**"]})
    system = await stage_system_prompt(office, runtime, team)
    assert WEB_BODY not in system


async def test_ac1_a_draft_path_rule_is_neither_in_the_prompt_nor_in_the_index(office, runtime, team):
    await add_guideline(office, spec={"files": ["src/web/**"]}, activate=False)
    system = await stage_system_prompt(office, runtime, team)
    assert WEB_TITLE not in system


async def test_ac2_the_prompt_has_one_line_with_id_title_and_glob(office, runtime, team):
    rule = await add_guideline(office, spec={"files": ["src/web/**"]})
    system = await stage_system_prompt(office, runtime, team)
    lines = [line for line in system.splitlines() if f"[{rule.id}]" in line]
    assert lines == [f"- [{rule.id}] {WEB_TITLE} (files src/web/**): given to you when you first read or edit a matching file"]


async def test_ac2_a_path_rule_of_another_stage_has_no_index_line(office, runtime, team):
    await add_guideline(office, spec={"files": ["src/web/**"]}, stage="plan")
    system = await stage_system_prompt(office, runtime, team)
    assert WEB_TITLE not in system


def test_ac2_files_that_are_not_a_list_of_text_is_refused_with_422(client):  # noqa: F811
    login(client)
    sent = {"title": WEB_TITLE, "body": WEB_BODY, "kind": "guideline", "spec": {"files": "src/web/**"}}
    response = client.post("/api/rules", json=sent, headers=HEADERS)
    assert response.status_code == 422
    assert "spec.files" in response.text


# ---- AC-3 … AC-7: the note after a tool -----------------------------------------------------------------------


async def test_ac3_read_of_a_matching_file_gives_a_note_with_id_title_and_body(office, tmp_path):
    gate, folder = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool("Read", {"file_path": str(folder / "src" / "web" / "app.py")}, "ok")
    assert note is not None
    assert "R-1" in note
    assert WEB_TITLE in note
    assert WEB_BODY in note


async def test_ac3_two_rules_matching_one_file_come_in_one_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule(), web_rule("R-2", API_TITLE, API_BODY)])
    note = await gate.after_tool("Read", {"file_path": "src/web/app.py"}, "ok")
    assert note is not None
    assert WEB_BODY in note
    assert API_BODY in note


async def test_ac3_a_file_outside_the_workspace_gives_no_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool("Read", {"file_path": str(tmp_path / "other" / "src" / "web" / "app.py")}, "ok")
    assert note is None


async def test_ac3_a_given_rule_shows_on_the_run_timeline(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    await gate.after_tool("Read", {"file_path": "src/web/app.py"}, "ok")
    titles = [act["title"] for act in await office.runs.activities(gate.run_id) if act["kind"] == "rule"]
    assert titles == [f"Đưa rule R-1 khi Read src/web/app.py: {WEB_TITLE}"]


async def test_ac4_write_of_a_new_matching_file_gives_the_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool("Write", {"file_path": "src/web/new.py"}, "ok")
    assert note is not None
    assert WEB_BODY in note


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Edit", {"file_path": "src/web/app.py"}),
        ("MultiEdit", {"file_path": "src/web/app.py"}),
        ("NotebookEdit", {"notebook_path": "src/web/report.ipynb"}),
    ],
)
async def test_ac4_every_editing_tool_gives_the_note(office, tmp_path, tool, args):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool(tool, args, "ok")
    assert note is not None
    assert WEB_BODY in note


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("Grep", {"pattern": "def", "path": "src/web/app.py"}),
        ("Glob", {"pattern": "src/web/**"}),
        ("Bash", {"command": "cat src/web/app.py", "file_path": "src/web/app.py"}),
    ],
)
async def test_ac4_other_tools_give_no_note(office, tmp_path, tool, args):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool(tool, args, "ok")
    assert note is None


async def test_ac4_a_failing_on_edit_and_the_rule_come_in_the_same_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()], {"on_edit": FAIL})
    note = await gate.after_tool("Edit", {"file_path": "src/web/app.py"}, "ok")
    assert note is not None
    assert "E999 bad syntax in src/web/app.py" in note
    assert WEB_BODY in note


async def test_ac5_a_rule_given_once_is_not_given_again_in_the_run(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    await gate.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    note = await gate.after_tool("Edit", {"file_path": "src/web/b.py"}, "ok")
    assert note is None


async def test_ac5_only_the_rule_not_given_yet_comes_in_the_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule(), web_rule("R-2", API_TITLE, API_BODY, ["src/web/api/**"])])
    await gate.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    note = await gate.after_tool("Read", {"file_path": "src/web/api/orders.py"}, "ok")
    assert note is not None
    assert API_BODY in note
    assert WEB_BODY not in note


async def test_ac6_a_file_outside_the_glob_gives_no_note(office, tmp_path):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool("Read", {"file_path": "src/core/x.py"}, "ok")
    assert note is None


@pytest.mark.parametrize(("path", "given"), [("src/webapp/a.py", False), ("src/web/a/b/c.py", True)])
async def test_ac6_double_star_crosses_folders_and_stops_at_the_folder_name(office, tmp_path, path, given):
    gate, _ = await gate_given(office, tmp_path, [web_rule()])
    note = await gate.after_tool("Read", {"file_path": path}, "ok")
    assert (note is not None) is given


async def test_ac7_a_new_run_gets_the_rule_again(office, tmp_path):
    first, _ = await gate_given(office, tmp_path, [web_rule()])
    await first.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    second = await next_run_gate(office, first)
    note = await second.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    assert note is not None
    assert WEB_BODY in note


async def test_ac7_the_new_run_gets_it_only_once(office, tmp_path):
    first, _ = await gate_given(office, tmp_path, [web_rule()])
    await first.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    second = await next_run_gate(office, first)
    await second.after_tool("Read", {"file_path": "src/web/a.py"}, "ok")
    note = await second.after_tool("Read", {"file_path": "src/web/b.py"}, "ok")
    assert note is None


# ---- AC-8: Kiro keeps the body in the prompt -------------------------------------------------------------------


async def test_ac8_kiro_system_prompt_has_the_body_of_a_path_rule(office, runtime, team):
    office.settings.ai_model = "kiro"
    await add_guideline(office, spec={"files": ["src/web/**"]})
    system = await stage_system_prompt(office, runtime, team)
    assert f"{WEB_TITLE}: {WEB_BODY}" in system


async def test_ac8_kiro_path_rule_that_does_not_fit_goes_to_rule_search(office):
    for n in range(6):
        await add_guideline(office, title=f"Quy ước module {n}", body="b" * 2150)
    scoped = await add_guideline(office, spec={"files": ["src/web/**"]}, body="w" * 2000)
    compiled = inline_scoped(await office.rules.compile(ticket=None, project=None, stage="build"))
    lines = compiled.guideline_lines()
    assert "w" * 2000 not in "\n".join(lines)
    assert lines[-1] == f"More rules apply (read with rule_search): {scoped.id} {WEB_TITLE}"


# ---- AC-9, AC-10: a check with globs runs only for matching files ----------------------------------------------


async def test_ac9_a_check_without_matching_files_is_skipped_and_its_command_does_not_run(office, tmp_path):
    repo = git_repo(tmp_path)
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    rule = await add_check(office, {"cmd": [PY, "-c", MARK], "files": ["db/**"]})
    result = await run_rule_check(office, rule, repo)
    assert result.status == "skipped"
    assert result.summary == f"{rule.id} Migration phải chạy được: không file đổi nào khớp db/**"
    assert not (repo / "ran.txt").exists()


async def test_ac9_a_builtin_check_without_matching_files_is_skipped(office, tmp_path):
    repo = git_repo(tmp_path)
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    rule = await add_check(office, {"builtin": "tests_changed", "files": ["db/**"]})
    result = await run_rule_check(office, rule, repo)
    assert result.status == "skipped"


async def test_ac9_a_workspace_that_is_not_git_runs_the_check(office, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    rule = await add_check(office, {"cmd": [PY, "-c", MARK], "files": ["db/**"]})
    result = await run_rule_check(office, rule, folder)
    assert result.status == "passed"
    assert (folder / "ran.txt").exists()


async def test_ac10_a_matching_file_runs_the_check_and_it_passes(office, tmp_path):
    repo = git_repo(tmp_path)
    (repo / "db").mkdir()
    (repo / "db" / "m1.sql").write_text("CREATE TABLE refunds (id INT);\n", encoding="utf-8")
    rule = await add_check(office, {"cmd": [PY, "-c", MARK], "files": ["db/**"]})
    result = await run_rule_check(office, rule, repo)
    assert result.status == "passed"
    assert (repo / "ran.txt").exists()


async def test_ac10_a_matching_file_runs_the_check_and_it_fails(office, tmp_path):
    repo = git_repo(tmp_path)
    (repo / "db").mkdir()
    (repo / "db" / "m1.sql").write_text("CREATE TABLE refunds (id INT);\n", encoding="utf-8")
    rule = await add_check(office, {"cmd": [PY, "-c", "import sys; sys.exit(1)"], "files": ["db/**"]})
    result = await run_rule_check(office, rule, repo)
    assert result.status == "failed"


# ---- AC-11, AC-12: saving the glob ------------------------------------------------------------------------------


def test_ac11_a_rule_added_with_a_glob_is_listed_with_it(client):  # noqa: F811
    login(client)
    sent = {"title": WEB_TITLE, "body": WEB_BODY, "kind": "guideline", "spec": {"files": ["src/web/**"]}}
    added = client.post("/api/rules", json=sent, headers=HEADERS).json()
    listed = {r["id"]: r for r in client.get("/api/rules").json()}
    assert listed[added["id"]]["spec"]["files"] == ["src/web/**"]


async def test_ac11_an_empty_glob_list_is_a_rule_of_every_file(office):
    rule = await add_guideline(office, spec={"files": []})
    compiled = await office.rules.compile(ticket=None, project=None, stage="build")
    assert [r.id for r in compiled.guidelines] == [rule.id]
    assert compiled.scoped == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_ac11_ac12_rule_form_functions_pass_their_node_tests() -> None:
    script = Path(__file__).parent / "js" / "rules.test.mjs"
    done = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stdout + done.stderr


def test_ac12_an_edit_with_a_new_glob_is_a_new_version_and_keeps_the_old_one(client):  # noqa: F811
    login(client)
    sent = {"title": WEB_TITLE, "body": WEB_BODY, "kind": "guideline", "spec": {"files": ["src/web/**"]}}
    added = client.post("/api/rules", json=sent, headers=HEADERS).json()
    edited = client.put(f"/api/rules/{added['id']}", json={**sent, "spec": {"files": ["src/api/**"]}}, headers=HEADERS).json()
    versions = client.get(f"/api/rules/{added['id']}").json()["versions"]
    assert edited["version"] == added["version"] + 1
    assert edited["spec"]["files"] == ["src/api/**"]
    assert [v["spec"].get("files") for v in versions] == [["src/web/**"], ["src/api/**"]]


def test_ac12_an_edit_of_the_glob_keeps_when_paths(client):  # noqa: F811
    login(client)
    sent = {"title": WEB_TITLE, "body": WEB_BODY, "kind": "guideline", "spec": {"when": {"paths": ["*.py"]}, "files": ["src/web/**"]}}
    added = client.post("/api/rules", json=sent, headers=HEADERS).json()
    edited = client.put(f"/api/rules/{added['id']}", json={**sent, "spec": {"when": {"paths": ["*.py"]}, "files": ["src/api/**"]}}, headers=HEADERS).json()
    assert edited["spec"] == {"when": {"paths": ["*.py"]}, "files": ["src/api/**"]}


# ---- AC-13: the old "repo has a file" field keeps its meaning ----------------------------------------------------


async def python_project(office: Office, tmp_path: Path) -> Any:
    repo = git_repo(tmp_path)
    return await office.projects.create("billing", path=str(repo), access=ProjectAccess.READ_ONLY)


async def test_ac13_a_rule_with_only_when_paths_keeps_its_body_in_the_prompt(office, tmp_path):
    project = await python_project(office, tmp_path)
    await add_guideline(office, spec={"when": {"paths": ["*.py"]}})
    compiled = await office.rules.compile(ticket=None, project=project, stage="build")
    assert f"[R-1] {WEB_TITLE}: {WEB_BODY}" in compiled.guideline_lines()


async def test_ac13_a_rule_with_when_paths_and_files_has_only_the_index_line(office, tmp_path):
    project = await python_project(office, tmp_path)
    await add_guideline(office, spec={"when": {"paths": ["*.py"]}, "files": ["src/web/**"]})
    compiled = await office.rules.compile(ticket=None, project=project, stage="build")
    assert compiled.guideline_lines() == [f"[R-1] {WEB_TITLE} (files src/web/**): given to you when you first read or edit a matching file"]


# ---- AC-14: 14,000 characters of guidelines are not cut -----------------------------------------------------------


async def test_ac14_twelve_thousand_characters_of_guidelines_are_all_in_the_prompt(office, runtime, team):
    bodies = [str(n) * (2000 - len(f"Quy ước module {n}")) for n in range(6)]
    for n, body in enumerate(bodies):
        await add_guideline(office, title=f"Quy ước module {n}", body=body)
    system = await stage_system_prompt(office, runtime, team)
    assert [body in system for body in bodies] == [True] * 6


async def test_ac14_over_the_budget_the_rest_goes_to_rule_search_and_no_body_is_cut(office, runtime, team):
    # the team's six rules come before the two global ones (a narrower scope first), so the global ones are left out
    bodies = [str(n) * (2000 - len(f"Quy ước module {n}")) for n in range(8)]
    for n, body in enumerate(bodies[:6]):
        await add_guideline(office, title=f"Quy ước module {n}", body=body, scope=f"team:{team.id}")
    await add_guideline(office, title="Quy ước module 6", body=bodies[6])
    await add_guideline(office, title="Quy ước module 7", body=bodies[7])
    system = await stage_system_prompt(office, runtime, team)
    search_line = next(line for line in system.splitlines() if line.startswith("- More rules apply"))
    assert [body in system for body in bodies] == [True] * 6 + [False] * 2
    assert "Quy ước module 6" in search_line
    assert "Quy ước module 7" in search_line
