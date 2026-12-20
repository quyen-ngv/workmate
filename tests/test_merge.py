"""SI-20: the "Merge into <main>" button for repos without a code host: test the merge result, fast-forward main, pass the gate."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import pkgutil
import re
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.errors import Conflict
from mimions.domain.work import ProjectAccess, Ticket
from mimions.engine.workspace import branch_name
from mimions.services.merges import MergeError
from mimions.web.server import create_app

from .fake_adapters import connect, install, uninstall
from .fakes import FakeRuntime
from .seed import install_positions, seed_db
from .test_web import HEADERS, TOKEN, login

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@x", "-c", "commit.gpgsign=false"]

# The project's test command: records where it ran, optionally waits for a flag file, then checks files exist.
CHECK = """\
import os, pathlib, sys, time
log, need, flag = sys.argv[1], sys.argv[2], sys.argv[3]
pathlib.Path(log).write_text(os.getcwd(), encoding="utf-8")
if flag != "-":
    pathlib.Path(flag + ".started").write_text("1")
    while not os.path.exists(flag):
        time.sleep(0.05)
missing = [f for f in need.split(",") if f and not os.path.exists(f)]
if missing:
    print("missing files:", missing)
    sys.exit(1)
print("all good")
"""


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    await o.close()


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *IDENTITY, *args], check=True, capture_output=True, text=True).stdout.strip()


def commit(path: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")


async def at_pr(office: Office, tmp_path: Path, *, title: str = "Nghỉ phép") -> tuple[Ticket, Path, Path]:
    """A root ticket of a worktree project at stage pr, the AI done with the stage: (root, project folder, worktree)."""
    repo = tmp_path / "leave"
    project = await office.projects.create("Leave", path=str(repo), access=ProjectAccess.WORKTREE)
    root = await office.tickets.create(title, project_id=project.id)
    ws = await office.workspaces.realize(root, project, await office.org.find_position("writer"), root)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code' WHERE id = ?", (root.id,))
    await office.db.execute(
        "INSERT INTO stage_runs(ticket_id, stage, attempt, started_at, finished_at, outcome, checks_json) VALUES (?, 'pr', 1, ?, ?, 'completed', '[]')",
        (root.id, "2026-11-03T00:00:00Z", "2026-11-03T01:00:00Z"),
    )
    return await office.tickets.get(root.id), repo, ws.path


async def use_check(office: Office, tmp_path: Path, need: str, *, flag: str = "-", test_command: str | None = None) -> Path:
    script = tmp_path / "check.py"
    script.write_text(CHECK, encoding="utf-8")
    log = tmp_path / "cwd.log"
    project = await office.projects.find("Leave")
    assert project
    await office.projects.configure(project.id, profile={"test": [sys.executable, str(script), str(log), need, flag]}, test_command=test_command)
    return log


async def comments(office: Office, ticket: Ticket) -> str:
    return "\n".join(c.body for c in await office.tickets.comments(ticket.id))


async def wait_for(path: Path) -> None:
    for _ in range(400):
        if path.exists():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


# ---- AC-1 ----------------------------------------------------------------------------------------------------


async def test_ac1_status_available_only_for_root_without_code_host(office: Office, tmp_path: Path, monkeypatch) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    panel = await office.merges.panel(root.key)
    assert panel["available"] and panel["ready"] and not panel["running"]
    assert panel["branch"] == branch_name(root) and panel["main"] == "main"

    await office.db.execute("UPDATE stage_runs SET finished_at = NULL, outcome = NULL WHERE ticket_id = ?", (root.id,))
    waiting = await office.merges.panel(root.key)
    assert waiting["available"] and not waiting["ready"] and "AI chưa xong" in waiting["reason"]
    with pytest.raises(MergeError, match="AI chưa xong"):
        await office.merges.start(root.key, by="user")
    await office.db.execute("UPDATE stage_runs SET finished_at = '2026-11-03T01:00:00Z', outcome = 'completed' WHERE ticket_id = ?", (root.id,))

    child = await office.tickets.create("Con", project_id=root.project_id, parent_id=root.id)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code' WHERE id = ?", (child.id,))
    assert (await office.merges.panel(child.key))["available"] is False

    install()
    await connect(office, "fake_code")  # a code host: the work is merged there, as a pull request
    assert (await office.merges.panel(root.key))["available"] is False
    await office.connections.remove("fake-code")
    uninstall()

    await office.db.execute("UPDATE tickets SET pr_url = 'https://example.org/pr/1' WHERE id = ?", (root.id,))
    assert (await office.merges.panel(root.key))["available"] is False
    with pytest.raises(MergeError):
        await office.merges.start(root.key, by="user")


# ---- AC-2 ----------------------------------------------------------------------------------------------------


async def test_ac2_merge_tests_the_merge_result_and_passes_the_gate(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "def balance():\n    return 12\n"}, "leave")
    m0 = commit(repo, {"holiday.py": "DAYS = 11\n"}, "main moved on")
    log = await use_check(office, tmp_path, "leave.py,holiday.py")

    assert await office.merges.start(root.key, by="user") == {"started": True, "root": root.key}
    await office.merges.wait(root.key)

    head = git(repo, "rev-parse", "main")
    assert git(repo, "rev-list", "--parents", "-n", "1", head).split()[1:] == [m0, tip]
    ran_in = Path(log.read_text(encoding="utf-8"))
    assert ran_in.resolve() != repo.resolve() and ".merge-" in ran_in.name
    assert not ran_in.exists()  # the scratch worktree is gone
    assert git(repo, "status", "--porcelain") == ""
    products = [p for p in await office.tickets.work_products(root.id) if p["kind"] == "merge"]
    assert products and head.startswith(products[-1]["ref"])
    audit = await office.db.fetchall("SELECT outcome FROM audit_log WHERE action = 'git:merge'")
    assert [a["outcome"] for a in audit] == ["merged"]
    text = await comments(office, root)
    assert "Đã merge" in text and "check.py" in text and "🔓 merge" in text
    assert (await office.tickets.get(root.id)).stage != "pr"


# ---- AC-3 ----------------------------------------------------------------------------------------------------


async def test_ac3_failing_test_on_merge_result_keeps_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    m0 = commit(repo, {"holiday.py": "DAYS = 11\n"}, "main moved on")
    # passes on the branch tip (no holiday.py there), fails once main's commit is in
    script = tmp_path / "nohol.py"
    script.write_text("import os, sys\nprint('holiday.py breaks leave')\nsys.exit(1 if os.path.exists('holiday.py') else 0)\n", encoding="utf-8")
    project = await office.projects.find("Leave")
    assert project
    await office.projects.configure(project.id, profile={"test": [sys.executable, str(script)]})
    assert subprocess.run([sys.executable, str(script)], cwd=ws).returncode == 0

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == m0
    assert git(repo, "status", "--porcelain") == ""
    assert not (office.settings.workspaces_dir / f".merge-{root.key}").exists()
    text = await comments(office, root)
    assert "nohol.py" in text and "holiday.py breaks leave" in text
    assert (await office.tickets.get(root.id)).stage == "pr"
    audit = await office.db.fetchall("SELECT outcome FROM audit_log WHERE action = 'git:merge'")
    assert [a["outcome"] for a in audit] == ["failed"]
    assert (await office.merges.panel(root.key))["ready"]  # the button is back for another try


# ---- AC-4 ----------------------------------------------------------------------------------------------------


async def test_ac4_conflict_keeps_main_and_names_files(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(repo, {"leave.py": "x = 0\n"}, "base")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "branch")
    m0 = commit(repo, {"leave.py": "x = 2\n"}, "main")

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == m0
    assert not (office.settings.workspaces_dir / f".merge-{root.key}").exists()
    text = await comments(office, root)
    assert "xung đột" in text and "leave.py" in text
    assert (await office.tickets.get(root.id)).stage == "pr"


# ---- AC-5 ----------------------------------------------------------------------------------------------------


async def test_ac5_main_moved_during_test_is_cancelled(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    flag = tmp_path / "go"
    await use_check(office, tmp_path, "leave.py", flag=str(flag))

    await office.merges.start(root.key, by="user")
    await wait_for(Path(f"{flag}.started"))
    moved = commit(repo, {"other.py": "y = 1\n"}, "someone else")
    flag.write_text("1")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == moved
    assert "nhánh chính đã đổi trong lúc test" in (await comments(office, root)).lower()
    assert (await office.tickets.get(root.id)).stage == "pr"


# ---- AC-6 ----------------------------------------------------------------------------------------------------


async def test_ac6_profile_test_wins_over_test_command(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    other = tmp_path / "test_command_ran"
    shell = f'"{sys.executable}" -c "import pathlib; pathlib.Path(r\'{other}\').write_text(\'1\')"'
    log = await use_check(office, tmp_path, "leave.py", test_command=shell)

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert log.exists() and not other.exists()
    assert (await office.tickets.get(root.id)).stage != "pr"


async def test_ac6_test_command_runs_when_profile_has_none(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    marker = tmp_path / "test_command_ran"
    project = await office.projects.find("Leave")
    assert project
    shell = f'"{sys.executable}" -c "import pathlib; pathlib.Path(r\'{marker}\').write_text(\'1\')"'
    await office.projects.configure(project.id, test_command=shell)

    result = await office.merges.merge(root.key, by="user")
    assert result["merged"] and marker.exists()


async def test_ac6_merge_without_test_command_says_untested(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert tip in git(repo, "rev-list", "main")
    assert "không có lệnh test" in await comments(office, root)
    assert (await office.tickets.get(root.id)).stage != "pr"


# ---- AC-7 ----------------------------------------------------------------------------------------------------


@pytest.fixture
def office_client(tmp_path):
    office = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    app = create_app(office, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        seed_db(office.settings.db_path)
        await office.open()
        await install_positions(office)
        yield
        await office.merges.close()
        await office.db.close()

    app.router.lifespan_context = lifespan
    with TestClient(app, base_url="http://localhost:8765") as c:
        yield office, c


def test_ac7_second_start_is_rejected_while_running(office_client, tmp_path: Path) -> None:
    office, c = office_client
    login(c)
    root, repo, ws = c.portal.call(at_pr, office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    flag = tmp_path / "go"
    c.portal.call(lambda: use_check(office, tmp_path, "leave.py", flag=str(flag)))

    stage = c.get(f"/api/tickets/{root.key}/stage").json()
    assert stage["merge"]["available"] and stage["merge"]["ready"]  # AC-1 through the API the pane uses

    first = c.post(f"/api/tickets/{root.key}/merge/start", headers=HEADERS)
    assert first.status_code == 200, first.text
    second = c.post(f"/api/tickets/{root.key}/merge/start", headers=HEADERS)
    assert second.status_code == 409
    running = c.get(f"/api/tickets/{root.key}/stage").json()["merge"]
    assert running["running"] and not running["ready"]

    flag.write_text("1")
    c.portal.call(office.merges.wait, root.key)
    assert git(repo, "rev-list", "--merges", "--count", "main") == "1"


async def test_ac7_start_twice_in_process_raises_conflict(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    flag = tmp_path / "go"
    await use_check(office, tmp_path, "leave.py", flag=str(flag))
    await office.merges.start(root.key, by="user")
    with pytest.raises(Conflict):
        await office.merges.start(root.key, by="user")
    with pytest.raises(Conflict):
        await office.merges.merge(root.key, by="user")  # the old synchronous API waits its turn too
    flag.write_text("1")
    await office.merges.wait(root.key)
    assert git(repo, "rev-list", "--merges", "--count", "main") == "1"


# ---- SI-30 ---------------------------------------------------------------------------------------------------


def refuse_merges(repo: Path) -> None:
    """A pre-merge-commit hook that fails: the merge stops with no conflicted file (shared by every worktree)."""
    hook = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks" / "pre-merge-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook says no\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)


async def another_root(office: Office, root: Ticket, title: str) -> tuple[Ticket, Path]:
    """A second root ticket of the same project at stage pr, ready to merge: (root, worktree)."""
    project = await office.projects.get(root.project_id or "")
    other = await office.tickets.create(title, project_id=project.id)
    ws = await office.workspaces.realize(other, project, await office.org.find_position("writer"), other)
    await office.db.execute("UPDATE tickets SET stage = 'pr', stage_template = 'code' WHERE id = ?", (other.id,))
    await office.db.execute(
        "INSERT INTO stage_runs(ticket_id, stage, attempt, started_at, finished_at, outcome, checks_json) VALUES (?, 'pr', 1, ?, ?, 'completed', '[]')",
        (other.id, "2026-11-03T00:00:00Z", "2026-11-03T01:00:00Z"),
    )
    return await office.tickets.get(other.id), ws.path


async def test_si30_ac1_button_merge_error_is_not_called_conflict(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    m0 = git(repo, "rev-parse", "main")
    refuse_merges(repo)

    with pytest.raises(MergeError) as caught:
        await office.merges.merge(root.key, by="user")

    text = str(caught.value)
    assert "lỗi" in text and "hook says no" in text and "xung đột" not in text
    assert git(repo, "rev-parse", "main") == m0
    assert not (office.settings.workspaces_dir / f".merge-{root.key}").exists()


async def test_si30_ac5_second_ticket_same_repo_is_refused_at_once(office: Office, tmp_path: Path) -> None:
    first, repo, ws1 = await at_pr(office, tmp_path)
    commit(ws1, {"leave.py": "x = 1\n"}, "leave")
    second, ws2 = await another_root(office, first, "Ngày lễ")
    commit(ws2, {"holiday.py": "y = 1\n"}, "holiday")
    flag = tmp_path / "go"
    await use_check(office, tmp_path, "", flag=str(flag))

    outcomes = await asyncio.gather(office.merges.start(first.key, by="user"), office.merges.start(second.key, by="user"),
                                    return_exceptions=True)

    refused = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], Conflict), outcomes
    assert "Đang có một merge khác trên dự án này" in str(refused[0])
    assert len(office.merges._jobs) == 1
    winner = first if outcomes[0] == {"started": True, "root": first.key} else second
    loser = second if winner is first else first
    with pytest.raises(Conflict, match="Đang có một merge khác trên dự án này"):  # and again once the job runs
        await office.merges.start(loser.key, by="user")
    assert list(office.merges._jobs) == [winner.key]
    audit = await office.db.fetchall("SELECT ticket_id FROM audit_log WHERE action = 'git:merge'")
    assert loser.id not in [a["ticket_id"] for a in audit]  # a refused click writes no audit

    flag.write_text("1")
    await office.merges.wait(winner.key)
    assert git(repo, "rev-list", "--merges", "--count", "main") == "1"
    assert await office.merges.start(loser.key, by="user") == {"started": True, "root": loser.key}  # the job gave the repo back
    await office.merges.wait(loser.key)
    assert git(repo, "rev-list", "--merges", "--count", "main") == "2"


async def test_si30_ac5_click_refused_by_checks_gives_the_repo_back(office: Office, tmp_path: Path) -> None:
    first, repo, ws1 = await at_pr(office, tmp_path)
    commit(ws1, {"leave.py": "x = 1\n"}, "leave")
    empty, _ws2 = await another_root(office, first, "Chưa làm gì")

    with pytest.raises(MergeError, match="không có gì mới"):
        await office.merges.start(empty.key, by="user")

    assert await office.merges.start(first.key, by="user") == {"started": True, "root": first.key}
    await office.merges.wait(first.key)
    assert git(repo, "rev-list", "--merges", "--count", "main") == "1"


SPAWN = """\
import pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(sys.argv[1]).write_text(f"{child.pid}")
time.sleep(60)
"""


async def test_si30_ac6_cancelled_run_argv_kills_process_tree(tmp_path: Path) -> None:
    import psutil

    from mimions.services.checks import run_argv

    pids = tmp_path / "pids.txt"
    task = asyncio.get_running_loop().create_task(run_argv([sys.executable, "-c", SPAWN, str(pids)], tmp_path, timeout=120))
    await wait_for(pids)
    await asyncio.sleep(0.2)
    child = psutil.Process(int(pids.read_text()))
    tree = [child]  # the child and every process between it and this one (a venv launcher on Windows, the script)
    for parent in child.parents():
        if parent.pid == os.getpid():
            break
        tree.append(parent)
    assert len(tree) >= 2
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _gone, alive = psutil.wait_procs(tree, timeout=5)
        assert not alive, alive
    finally:
        for p in tree:
            with contextlib.suppress(psutil.Error):
                p.kill()


async def test_si30_ac7_unexpected_error_is_audited(office: Office, tmp_path: Path, monkeypatch) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")

    async def boom(*_a, **_k) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(office.merges, "_merge_locked", boom)
    with pytest.raises(RuntimeError, match="boom"):
        await office.merges.merge(root.key, by="user")

    audit = await office.db.fetchall("SELECT outcome, ticket_id, detail_json FROM audit_log WHERE action = 'git:merge'")
    assert [(a["outcome"], a["ticket_id"]) for a in audit] == [("failed", root.id)]
    assert "RuntimeError" in audit[0]["detail_json"] and "boom" in audit[0]["detail_json"]


# ---- AC-8 ----------------------------------------------------------------------------------------------------


def test_ac8_no_ai_tool_can_merge() -> None:
    import mimions.tools as tools_pkg
    from mimions.tools.registry import ToolDef

    names: list[str] = []
    for info in pkgutil.iter_modules(tools_pkg.__path__):
        module = importlib.import_module(f"mimions.tools.{info.name}")
        source = Path(module.__file__ or "").read_text(encoding="utf-8")
        assert "merges." not in source and "MergeService" not in source, info.name
        for value in vars(module).values():
            if isinstance(value, list):
                names += [t.name for t in value if isinstance(t, ToolDef)]
    assert names and not [n for n in names if "merge" in n.lower()]


# ---- checks before merging, stale knowledge ------------------------------------------------------------------


async def test_dirty_project_folder_is_refused_before_starting(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    commit(repo, {"readme.md": "a\n"}, "readme")
    (repo / "readme.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(MergeError, match="chưa commit"):
        await office.merges.start(root.key, by="user")
    assert not (await office.merges.panel(root.key))["running"]
    text = await comments(office, root)
    assert "Chưa merge được" in text and "chưa commit" in text  # BR-7: the reason is on the timeline
    audit = await office.db.fetchall("SELECT outcome, detail_json FROM audit_log WHERE action = 'git:merge'")
    assert [a["outcome"] for a in audit] == ["failed"] and "chưa commit" in audit[0]["detail_json"]


async def test_failure_after_main_moved_is_not_reported_as_main_unchanged(office: Office, tmp_path: Path, monkeypatch) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")

    async def broken(*_a, **_k) -> None:
        raise RuntimeError("db is gone")

    monkeypatch.setattr(office.tickets, "add_work_product", broken)
    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert tip in git(repo, "rev-list", "main")
    text = await comments(office, root)
    assert "chưa ghi được vào ticket" in text and "nhánh chính giữ nguyên" not in text
    assert (await office.tickets.get(root.id)).stage != "pr"  # main holds the merge: the gate still passes


async def test_gate_failure_after_merge_is_reported(office: Office, tmp_path: Path, monkeypatch) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")

    async def broken(*_a, **_k) -> None:
        raise RuntimeError("gate broke")

    monkeypatch.setattr(office.stages, "external_passed", broken)
    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert tip in git(repo, "rev-list", "main")
    text = await comments(office, root)
    assert "chưa qua được cổng merge" in text and "PR đã merge" in text
    assert not (await office.merges.panel(root.key))["running"]


async def test_leftover_scratch_worktree_is_cleaned_up(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")
    scratch = office.settings.workspaces_dir / f".merge-{root.key}"
    git(repo, "worktree", "add", "-q", "--detach", str(scratch), "main")  # an office that stopped mid-merge
    result = await office.merges.merge(root.key, by="user")
    assert result["merged"] and tip in git(repo, "rev-list", "main") and not scratch.exists()


async def test_knowledge_goes_stale_after_a_button_merge(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    note = await office.knowledge.note(kind="code_note", title="Số ngày phép", content="leave.py", by="Mimions", anchor={"path": "leave.py"})
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    commit(repo, {"holiday.py": "DAYS = 11\n"}, "main moved on")
    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)
    assert (await office.knowledge.get(note.id)).status == "stale"


# ---- AO-50: the merge gate (a short test run on the merge result when merge_test is off) ----------------------

# A test command that writes its arguments to $GATE_LOG, waits $GATE_SLEEP seconds and exits $GATE_EXIT after
# printing $GATE_SAY. Passed by -c: a path under tmp_path holds "pytest" and would make any command look like a runner.
RECORD = """\
import json, os, sys, time
with open(os.environ["GATE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
time.sleep(float(os.environ.get("GATE_SLEEP", "0")))
print(os.environ.get("GATE_SAY", "1 passed"))
sys.exit(int(os.environ.get("GATE_EXIT", "0")))
"""
RUNNER = [sys.executable, "-c", RECORD, "--runner=pytest"]  # takes test files: "pytest" is in an argument
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
RULE_TEST = """\
from pathlib import Path


def test_no_forbidden_import():
    for file in Path("src").rglob("*.py"):
        assert "import forbidden" not in file.read_text(encoding="utf-8"), file
"""


async def gate_on(office: Office, tmp_path: Path, test: list[list[str]], *, listed: list[str], env: dict[str, str] | None = None) -> Path:
    """merge_test off, the gate on with `listed`, the project's test commands `test`; returns the log of RECORD."""
    log = tmp_path / "gate.log"
    office.settings.checks_off = ["flaky_rerun", "merge_test"]
    office.settings.merge_gate_tests = listed
    project = await office.projects.find("Leave")
    assert project
    await office.projects.configure(project.id, profile={"test": test, "env": {"GATE_LOG": str(log), **(env or {})}})
    return log


def calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


async def test_ac1_branch_breaking_a_rule_merged_just_before_is_refused(office: Office, tmp_path: Path) -> None:
    rule, repo, ws_rule = await at_pr(office, tmp_path, title="Luật import")
    breaker, ws_breaker = await another_root(office, rule, "Dùng forbidden")
    commit(ws_rule, {"tests/test_rule.py": RULE_TEST}, "rule")
    commit(ws_breaker, {"src/app.py": "import forbidden\n"}, "use forbidden")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_rule.py"])
    await office.merges.start(rule.key, by="user")
    await office.merges.wait(rule.key)
    after_rule = git(repo, "rev-parse", "main")

    await office.merges.start(breaker.key, by="user")
    await office.merges.wait(breaker.key)

    assert git(repo, "rev-parse", "main") == after_rule
    assert re.search(r"tests[/\\]test_rule\.py::test_no_forbidden_import", await comments(office, breaker))


async def test_ac1_branch_keeping_the_rule_is_merged(office: Office, tmp_path: Path) -> None:
    rule, repo, ws_rule = await at_pr(office, tmp_path, title="Luật import")
    clean, ws_clean = await another_root(office, rule, "Không dùng forbidden")
    commit(ws_rule, {"tests/test_rule.py": RULE_TEST}, "rule")
    tip = commit(ws_clean, {"src/app.py": "import json\n"}, "use json")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_rule.py"])
    await office.merges.start(rule.key, by="user")
    await office.merges.wait(rule.key)

    await office.merges.start(clean.key, by="user")
    await office.merges.wait(clean.key)

    assert tip in git(repo, "rev-list", "main")
    assert "chốt nhanh pass trên kết quả merge: 1 file test" in await comments(office, clean)


async def test_ac1_listed_test_that_cannot_be_collected_refuses_the_merge(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(repo, {"tests/limits.py": "DAYS = 12\n", "tests/test_limit.py": "from limits import DAYS\n\n\ndef test_days():\n    assert DAYS == 12\n"}, "limit")
    git(ws, "merge", "-q", "main")
    git(ws, "rm", "-q", "tests/limits.py")
    git(ws, "commit", "-q", "-m", "drop limits")
    m0 = git(repo, "rev-parse", "main")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_limit.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == m0
    assert re.search(r"ERROR tests[/\\]test_limit\.py", await comments(office, root))


async def test_ac2_gate_gets_the_listed_files_and_the_branch_tests_only(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(repo, {"tests/test_layers.py": "", "tests/test_static_js.py": "", "tests/test_x.py": ""}, "tests")
    git(ws, "merge", "-q", "main")
    commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n", "leave.py": "x = 1\n"}, "leave")
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_layers.py", "tests/test_static_js.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == [["--runner=pytest", "tests/test_layers.py", "tests/test_static_js.py", "tests/test_x.py"]]


async def test_ac2_listed_file_missing_from_the_repo_is_left_out(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(repo, {"tests/test_layers.py": ""}, "tests")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_layers.py", "tests/missing.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == [["--runner=pytest", "tests/test_layers.py"]]


async def test_ac2_nothing_to_run_merges_and_says_so(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")
    log = await gate_on(office, tmp_path, [RUNNER], listed=[])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == []
    assert tip in git(repo, "rev-list", "main")
    assert "chốt nhanh không có test để chạy" in await comments(office, root)


async def test_ac2_command_that_takes_no_files_skips_the_gate(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    log = await gate_on(office, tmp_path, [[sys.executable, "-c", RECORD, "make-test"]], listed=[])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == []
    assert tip in git(repo, "rev-list", "main")
    assert "lệnh test của project không nhận danh sách file" in await comments(office, root)


async def test_ac2_lint_command_before_the_runner_is_not_run(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    log = await gate_on(office, tmp_path, [[sys.executable, "-c", RECORD, "lint"], RUNNER], listed=[])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == [["--runner=pytest", "tests/test_x.py"]]


async def red_gate(office: Office, tmp_path: Path) -> Ticket:
    """A ticket assigned to the AI whose merge the gate refuses (a failing test it names)."""
    root, _repo, ws = await at_pr(office, tmp_path)
    ai = await office.ensure_ai()
    await office.db.execute("UPDATE tickets SET assignee_actor_id = ? WHERE id = ?", (ai.id, root.id))
    commit(ws, {"tests/test_balance.py": "def test_balance():\n    assert 1 == 2\n"}, "balance")
    say = "FAILED tests/test_balance.py::test_balance - assert 1 == 2"
    await gate_on(office, tmp_path, [RUNNER], listed=[], env={"GATE_EXIT": "1", "GATE_SAY": say})
    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)
    return await office.tickets.get(root.id)


async def test_ac3_red_gate_wakes_the_ai_with_the_failing_test(office: Office, tmp_path: Path) -> None:
    root = await red_gate(office, tmp_path)

    wake = await office.wakes.pending_for(root.assignee_actor_id or "", root.id)

    assert wake is not None
    assert "tests/test_balance.py::test_balance" in wake.payload["reasons"][-1]["redo"]
    assert root.stage == "pr"


async def test_ac3_red_gate_reopens_the_pr_stage_and_greys_the_button(office: Office, tmp_path: Path) -> None:
    root = await red_gate(office, tmp_path)

    runs = await office.db.fetchall("SELECT outcome, finished_at FROM stage_runs WHERE ticket_id = ? AND stage = 'pr' ORDER BY id", (root.id,))
    panel = await office.merges.panel(root.key)

    assert [(r["outcome"], r["finished_at"] is None) for r in runs] == [("rejected", False), (None, True)]
    assert root.status == "todo"
    assert (panel["ready"], panel["reason"]) == (False, "AI chưa xong bước PR")


async def test_ac4_merge_test_on_runs_only_the_whole_suite(office: Office, tmp_path: Path) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_x.py"])
    office.settings.checks_off = ["flaky_rerun"]

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == [["--runner=pytest"]]


async def test_ac4_gate_off_for_the_ticket_runs_no_test(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_x.py"])
    await office.tickets.set_check_options(root.id, {"merge_gate": False})

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert calls(log) == []
    assert tip in git(repo, "rev-list", "main")
    assert "chốt nhanh tắt cho riêng ticket này" in await comments(office, root)


async def test_ac5_gate_over_its_cap_still_merges_with_a_warning(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    await gate_on(office, tmp_path, [RUNNER], listed=[], env={"GATE_SLEEP": "1.5"})
    office.settings.merge_gate_cap_s = 1

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert tip in git(repo, "rev-list", "main")
    assert re.search(r"quá trần 1 s \(chạy (1\.[5-9]|[2-9]\.\d|\d{2,}\.\d) s\)", await comments(office, root))


async def test_ac5_gate_within_its_cap_has_no_warning(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    tip = commit(ws, {"tests/test_x.py": "def test_x():\n    pass\n"}, "test")
    await gate_on(office, tmp_path, [RUNNER], listed=[])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert tip in git(repo, "rev-list", "main")
    assert "quá trần" not in await comments(office, root)


def test_ac6_new_office_has_the_gate_on_with_two_files_and_30_s(office_client) -> None:
    _office, c = office_client
    login(c)

    tests = c.get("/api/setup").json()["tests"]

    assert (tests["merge_gate"], tests["merge_gate_tests"], tests["merge_gate_cap_s"]) == (True, ["tests/test_layers.py", "tests/test_static_js.py"], 30)


def test_ac6_gate_list_and_cap_are_saved_in_the_config(office_client, tmp_path: Path) -> None:
    _office, c = office_client
    login(c)

    r = c.post("/api/setup/tests", json={"merge_gate_tests": ["tests/test_layers.py", " "], "merge_gate_cap_s": 45}, headers=HEADERS)

    saved = yaml.safe_load((tmp_path / "home" / "config.yaml").read_text(encoding="utf-8"))
    assert r.status_code == 200
    assert (saved["merge_gate_tests"], saved["merge_gate_cap_s"]) == (["tests/test_layers.py"], 45)


def test_ac6_negative_cap_is_422_and_not_saved(office_client) -> None:
    office, c = office_client
    login(c)

    r = c.post("/api/setup/tests", json={"merge_gate_cap_s": -1}, headers=HEADERS)

    assert r.status_code == 422
    assert office.settings.merge_gate_cap_s == 30


def test_ac6_a_ticket_turns_the_gate_off_for_itself(office_client, tmp_path: Path) -> None:
    office, c = office_client
    login(c)
    root, _repo, _ws = c.portal.call(at_pr, office, tmp_path)

    r = c.post(f"/api/tickets/{root.key}/checks", json={"merge_gate": False}, headers=HEADERS)

    assert r.json()["options"] == {"merge_gate": False}


# ---- AO-61: the merge gate runs its red tests again on the main commit of the merge ---------------------------

ROOTDIR = {"pytest.ini": "[pytest]\n"}  # pytest's rootdir is the repo, so FAILED lines name tests/... on Windows too
HOLIDAY_RED = "def test_holiday():\n    assert 'tết' == 'noel'\n\n\ndef test_weekend():\n    assert 6 == 7\n"
NEW_RED = "def test_new():\n    assert 'phép năm' == 'phép ốm'\n"
DAYS_TEST = """\
from pathlib import Path


def test_days():
    assert Path("days.txt").read_text(encoding="utf-8") == "12"
"""
CLOSED_TEST = """\
from pathlib import Path

import pytest


@pytest.mark.parametrize("day", ["sat", "sun"])
def test_open(day):
    assert day not in Path("closed.txt").read_text(encoding="utf-8").split()
"""


def many_tests(count: int) -> str:
    return "".join(f"def test_day_{n}():\n    pass\n\n\n" for n in range(count))


def failed_lines(count: int) -> str:
    return "\n".join(f"FAILED tests/test_days.py::test_day_{n} - assert False" for n in range(count))


async def merge_and_wait(office: Office, root: Ticket) -> None:
    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)


async def test_ao61_ac1_gate_red_only_on_a_test_red_on_main_merges_with_a_warning(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_holiday.py": "def test_holiday():\n    assert 'tết' == 'noel'\n"}, "holiday")
    git(ws, "merge", "-q", "main")
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_holiday.py"])

    await merge_and_wait(office, root)

    assert tip in git(repo, "rev-list", "main")
    assert f"⚠️ test đỏ sẵn trên main {m0[:7]}: tests/test_holiday.py::test_holiday" in await comments(office, root)


async def test_ao61_ac1_next_gate_command_still_runs_after_tests_red_on_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    commit(repo, {**ROOTDIR, "tests/test_holiday.py": HOLIDAY_RED}, "holiday")
    git(ws, "merge", "-q", "main")
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")
    log = await gate_on(office, tmp_path, [PYTEST, RUNNER], listed=["tests/test_holiday.py"])

    await merge_and_wait(office, root)

    assert ["--runner=pytest", "tests/test_holiday.py"] in calls(log)
    assert tip in git(repo, "rev-list", "main")


async def test_ao61_ac1_warning_names_every_test_red_on_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_holiday.py": HOLIDAY_RED}, "holiday")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await gate_on(office, tmp_path, [PYTEST, RUNNER], listed=["tests/test_holiday.py"])

    await merge_and_wait(office, root)

    expected = f"⚠️ test đỏ sẵn trên main {m0[:7]}: tests/test_holiday.py::test_holiday, tests/test_holiday.py::test_weekend"
    assert expected in await comments(office, root)


async def test_ao61_ac2_test_green_on_main_keeps_main_and_blames_the_branch(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_days.py": DAYS_TEST, "days.txt": "12"}, "days")
    git(ws, "merge", "-q", "main")
    commit(ws, {"days.txt": "10"}, "fewer days")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_days.py"])

    await merge_and_wait(office, root)

    assert git(repo, "rev-parse", "main") == m0
    assert f"test đỏ do nhánh (qua trên main {m0[:7]} hoặc main chưa có): tests/test_days.py::test_days" in await comments(office, root)


async def test_ao61_ac2_red_test_main_does_not_have_blames_the_branch(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, ROOTDIR, "pytest rootdir")
    git(ws, "merge", "-q", "main")
    commit(ws, {"tests/test_new.py": NEW_RED}, "new test")
    await gate_on(office, tmp_path, [PYTEST], listed=[])

    await merge_and_wait(office, root)

    assert git(repo, "rev-parse", "main") == m0
    assert f"test đỏ do nhánh (qua trên main {m0[:7]} hoặc main chưa có): tests/test_new.py::test_new" in await comments(office, root)


async def test_ao61_ac3_red_on_main_and_red_by_the_branch_are_listed_apart(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_holiday.py": "def test_holiday():\n    assert 'tết' == 'noel'\n"}, "holiday")
    git(ws, "merge", "-q", "main")
    commit(ws, {"tests/test_new.py": NEW_RED}, "new test")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_holiday.py"])

    await merge_and_wait(office, root)

    expected = (f"test đỏ do nhánh (qua trên main {m0[:7]} hoặc main chưa có): tests/test_new.py::test_new — gộp main hoặc sửa test"
                " · đỏ sẵn trên main: tests/test_holiday.py::test_holiday")
    assert expected in await comments(office, root)


async def test_ao61_ac3_parameters_of_one_test_are_split_by_where_they_are_red(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_closed.py": CLOSED_TEST, "closed.txt": "sat"}, "closed days")
    git(ws, "merge", "-q", "main")
    commit(ws, {"closed.txt": "sat sun"}, "close on sunday")
    await gate_on(office, tmp_path, [PYTEST], listed=["tests/test_closed.py"])

    await merge_and_wait(office, root)

    expected = (f"test đỏ do nhánh (qua trên main {m0[:7]} hoặc main chưa có): tests/test_closed.py::test_open[sun] — gộp main hoặc sửa test"
                " · đỏ sẵn trên main: tests/test_closed.py::test_open[sat]")
    assert expected in await comments(office, root)


async def test_ao61_ac4_red_gate_without_failed_lines_runs_nothing_on_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_x.py": "def test_x():\n    pass\n"}, "x")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    say = "ERROR tests/test_x.py - ImportError: cannot import name 'DAYS'"
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_x.py"], env={"GATE_EXIT": "1", "GATE_SAY": say})

    await merge_and_wait(office, root)

    assert (git(repo, "rev-parse", "main"), calls(log)) == (m0, [["--runner=pytest", "tests/test_x.py"]])


async def test_ao61_ac4_red_gate_of_another_runner_runs_nothing_on_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/leave.test.js": "def test_x(): pass\n"}, "js test")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    jest = [sys.executable, "-c", RECORD, "--runner=jest"]
    env = {"GATE_EXIT": "1", "GATE_SAY": "FAILED tests/leave.test.js::test_x"}
    log = await gate_on(office, tmp_path, [jest], listed=["tests/leave.test.js"], env=env)

    await merge_and_wait(office, root)

    assert (git(repo, "rev-parse", "main"), calls(log)) == (m0, [["--runner=jest", "tests/leave.test.js"]])


async def test_ao61_ac5_twenty_tests_red_on_main_are_run_again_and_merge(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_days.py": many_tests(20)}, "days")
    git(ws, "merge", "-q", "main")
    tip = commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_days.py"], env={"GATE_EXIT": "1", "GATE_SAY": failed_lines(20)})

    await merge_and_wait(office, root)

    assert tip in git(repo, "rev-list", "main")
    assert f"⚠️ test đỏ sẵn trên main {m0[:7]}: tests/test_days.py::test_day_0" in await comments(office, root)


async def test_ao61_ac5_twenty_one_red_tests_run_nothing_on_main(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    m0 = commit(repo, {**ROOTDIR, "tests/test_days.py": many_tests(21)}, "days")
    git(ws, "merge", "-q", "main")
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    log = await gate_on(office, tmp_path, [RUNNER], listed=["tests/test_days.py"], env={"GATE_EXIT": "1", "GATE_SAY": failed_lines(21)})

    await merge_and_wait(office, root)

    assert (git(repo, "rev-parse", "main"), calls(log)) == (m0, [["--runner=pytest", "tests/test_days.py"]])
