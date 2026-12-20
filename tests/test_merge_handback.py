"""AO-51: a button merge that conflicts or fails the tests on the merge result becomes a binding direction for the
ticket's AI (a steer comment from the office and a wake); other refusals stay a "❌" comment."""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.work import Ticket
from mimions.services.merges import MergeError

from .fakes import FakeRuntime
from .seed import install_positions, seed_db
from .test_merge import at_pr, comments, commit, git, use_check, wait_for

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

CONFLICT_STEPS = "merge nhánh chính mới nhất vào nhánh, gỡ xung đột giữ cả hai phía, chạy lại test liên quan, commit, gọi stage_complete"


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home", approval_wait_s=0.05), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    await install_positions(o)
    yield o
    await o.close()


async def assigned(office: Office, ticket: Ticket) -> str:
    """Give the ticket to the AI; returns its actor id."""
    actor = await office.ensure_ai()
    await office.db.execute("UPDATE tickets SET assignee_actor_id = ? WHERE id = ?", (actor.id, ticket.id))
    return actor.id


async def wakes(office: Office, ticket: Ticket) -> list[dict]:
    rows = await office.db.fetchall("SELECT actor_id, source, payload_json FROM wake_requests WHERE ticket_id = ? ORDER BY id", (ticket.id,))
    return [{"actor_id": r["actor_id"], "source": r["source"], "payload": json.loads(r["payload_json"])} for r in rows]


async def steers(office: Office, ticket: Ticket) -> list[str]:
    return [c.body for c in await office.tickets.comments(ticket.id) if c.author_kind == "steer"]


def conflicting(repo: Path, ws: Path, files: list[str]) -> str:
    """The branch and main change the same lines of `files`; returns main's tip."""
    commit(repo, dict.fromkeys(files, "x = 0\n"), "base")
    git(ws, "merge", "-q", "main")
    commit(ws, dict.fromkeys(files, "x = 1\n"), "branch")
    return commit(repo, dict.fromkeys(files, "x = 2\n"), "main")


async def failing_test(office: Office, tmp_path: Path, script_body: str) -> Path:
    """The project's test command: `script_body` run as a Python script."""
    script = tmp_path / "nohol.py"
    script.write_text(script_body, encoding="utf-8")
    project = await office.projects.find("Leave")
    assert project
    await office.projects.configure(project.id, profile={"test": [sys.executable, str(script)]})
    return script


BREAKS = "import sys\nprint('holiday.py breaks leave')\nsys.exit(1)\n"


# ---- AC-1 ----------------------------------------------------------------------------------------------------


async def test_ac1_conflict_gives_the_ai_a_direction_naming_the_file(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    m0 = conflicting(repo, ws, ["leave.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == m0
    given = await steers(office, root)
    assert len(given) == 1
    assert given[0].startswith("🧭 Chỉ dẫn từ office:")
    assert "leave.py" in given[0]
    assert CONFLICT_STEPS in given[0]


async def test_ac1_conflict_in_two_files_names_both(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    conflicting(repo, ws, ["leave.py", "holiday.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    given = await steers(office, root)
    assert len(given) == 1
    assert "leave.py" in given[0]
    assert "holiday.py" in given[0]


async def test_ac1_conflict_direction_is_binding_at_stage_pr(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    conflicting(repo, ws, ["leave.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    audit = await office.db.fetchall("SELECT detail_json FROM audit_log WHERE action = 'stage:steer' AND ticket_id = ?", (root.id,))
    assert [json.loads(a["detail_json"])["stage"] for a in audit] == ["pr"]
    assert (await office.tickets.get(root.id)).stage == "pr"


# ---- AC-2 ----------------------------------------------------------------------------------------------------


async def test_ac2_conflict_wakes_the_assignee_with_the_direction(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    actor_id = await assigned(office, root)
    conflicting(repo, ws, ["leave.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    woken = await wakes(office, root)
    assert [(w["actor_id"], w["source"]) for w in woken] == [(actor_id, "comment")]
    assert "leave.py" in woken[0]["payload"]["reasons"][0]["steer"]
    assert CONFLICT_STEPS in woken[0]["payload"]["reasons"][0]["steer"]


async def test_ac2_successful_merge_gives_no_direction(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert await steers(office, root) == []
    assert '"steer"' not in json.dumps(await wakes(office, root))


async def test_ac2_office_direction_is_not_a_self_improvement_signal(office: Office, tmp_path: Path) -> None:
    root, _repo, _ws = await at_pr(office, tmp_path)
    await office.stages.steer(root.id, "Merge bị xung đột ở: leave.py", by="office")
    await office.stages.steer(root.id, "giữ API cũ của leave.py", by="user")

    text, _count, _light = await office.self_improve.corrections("2000-01-01")

    assert "Chỉ dẫn từ Owner: giữ API cũ của leave.py" in text
    assert "Chỉ dẫn từ office" not in text


# ---- AC-3 ----------------------------------------------------------------------------------------------------


async def test_ac3_failing_test_gives_the_ai_the_command_exit_code_and_log(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    actor_id = await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    m0 = git(repo, "rev-parse", "main")
    await failing_test(office, tmp_path, BREAKS)

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert git(repo, "rev-parse", "main") == m0
    given = await steers(office, root)
    assert len(given) == 1
    assert "nohol.py" in given[0]
    assert "exit 1" in given[0]
    assert "holiday.py breaks leave" in given[0]
    assert [(w["actor_id"], w["source"]) for w in await wakes(office, root)] == [(actor_id, "comment")]


async def test_ac3_failing_test_direction_keeps_the_last_1500_characters_of_the_log(office: Office, tmp_path: Path) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await failing_test(office, tmp_path, "import sys\nsys.stdout.write('LOGSTART' + 'x' * 2492 + 'y' * 1500)\nsys.exit(1)\n")

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    given = await steers(office, root)
    assert len(given) == 1
    assert "y" * 1500 in given[0]
    assert "x" + "y" * 1500 not in given[0]
    assert "LOGSTART" not in given[0]


# ---- AC-4 ----------------------------------------------------------------------------------------------------


async def test_ac4_log_without_secret_reaches_the_ai_word_for_word(office: Office, tmp_path: Path) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await failing_test(office, tmp_path, BREAKS)

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert "holiday.py breaks leave" in (await steers(office, root))[0]
    assert "holiday.py breaks leave" in (await wakes(office, root))[0]["payload"]["reasons"][0]["steer"]


async def test_ac4_secret_in_test_log_is_masked_in_comment_and_wake(office: Office, tmp_path: Path) -> None:
    masked = "leave-api-7Qm2Zx9Kp4Rt"  # a value the office masks, as it does with a registered credential
    office.redact.register(masked)
    root, _repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await failing_test(office, tmp_path, f"import sys\nprint('value {masked}')\nsys.exit(1)\n")

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    assert masked not in await comments(office, root)
    assert masked not in json.dumps(await wakes(office, root))


# ---- AC-5 ----------------------------------------------------------------------------------------------------


async def test_ac5_uncommitted_branch_is_only_a_comment(office: Office, tmp_path: Path) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    (ws / "leave.py").write_text("x = 2\n", encoding="utf-8")

    with pytest.raises(MergeError, match="chưa commit"):
        await office.merges.start(root.key, by="user")

    assert "❌ Chưa merge được" in await comments(office, root)
    assert await steers(office, root) == []
    assert await wakes(office, root) == []


async def test_ac5_main_moved_during_test_is_only_a_comment(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    await assigned(office, root)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    flag = tmp_path / "go"
    await use_check(office, tmp_path, "leave.py", flag=str(flag))

    await office.merges.start(root.key, by="user")
    await wait_for(Path(f"{flag}.started"))
    commit(repo, {"other.py": "y = 1\n"}, "someone else")
    flag.write_text("1")
    await office.merges.wait(root.key)

    assert "❌ Chưa merge được" in await comments(office, root)
    assert await steers(office, root) == []
    assert await wakes(office, root) == []


# ---- AC-6 ----------------------------------------------------------------------------------------------------


async def test_ac6_conflict_without_assignee_stays_a_comment(office: Office, tmp_path: Path) -> None:
    root, repo, ws = await at_pr(office, tmp_path)
    conflicting(repo, ws, ["leave.py"])

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    text = await comments(office, root)
    assert "❌ Chưa merge được" in text
    assert "xung đột ở: leave.py" in text
    assert await steers(office, root) == []
    assert await wakes(office, root) == []


async def test_ac6_failing_test_without_assignee_stays_a_comment(office: Office, tmp_path: Path) -> None:
    root, _repo, ws = await at_pr(office, tmp_path)
    commit(ws, {"leave.py": "x = 1\n"}, "leave")
    await failing_test(office, tmp_path, BREAKS)

    await office.merges.start(root.key, by="user")
    await office.merges.wait(root.key)

    text = await comments(office, root)
    assert "❌ Chưa merge được" in text
    assert "Test lỗi" in text
    assert await steers(office, root) == []
    assert await wakes(office, root) == []
