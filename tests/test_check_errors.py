"""AO-23: what the AI reads of a failed check: the error lines filtered out of the log (40 lines, 3,000 characters a
check), every failed check named within 8,000 characters, with the path of the full log."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from mimions.app import Office
from mimions.config import Settings
from mimions.domain.work import ProjectAccess
from mimions.services.check_errors import filter_log, render_failed

from .fakes import FakeRuntime
from .seed import seed_db

FAILURES = """=================================== FAILURES ===================================
_______________________________ test_total_vat ________________________________

    def test_total_vat():
>       assert total([100], vat=0.1) == 110
E       assert 100.0 == 110
E        +  where 100.0 = total([100], vat=0.1)

tests/test_cart.py:41: AssertionError
_____________________________ test_refund_partial _____________________________

    def test_refund_partial():
>       assert refund(order, 30) == 70
E       assert 100 == 70

tests/test_refund.py:18: AssertionError
=========================== short test summary info ============================
FAILED tests/test_cart.py::test_total_vat - assert 100.0 == 110
FAILED tests/test_refund.py::test_refund_partial - assert 100 == 70
======================== 2 failed, 470 passed in 12.31s ========================"""


def pytest_log(passed: int = 470) -> str:
    """A pytest run of about 500 lines: many passing tests, then 2 failures."""
    head = ["============================= test session starts ==============================", "collected 472 items", ""]
    rows = [f"tests/test_shop_{n:03}.py::test_checkout_{n:03} PASSED" for n in range(passed)]
    return "\n".join([*head, *rows, *FAILURES.splitlines()])


def lines_of(text: str) -> list[str]:
    return text.splitlines()


# ---- AC-11: the error lines of a failed check ------------------------------------------------------------------------


def test_ac11_pytest_log_keeps_both_failed_tests_and_their_error_lines() -> None:
    log = pytest_log()

    detail = filter_log(log)

    assert len(lines_of(log)) > 490
    assert "FAILED tests/test_cart.py::test_total_vat - assert 100.0 == 110" in detail
    assert "FAILED tests/test_refund.py::test_refund_partial - assert 100 == 70" in detail
    assert "E       assert 100.0 == 110" in detail
    assert "E       assert 100 == 70" in detail
    assert "test_checkout_005 PASSED" not in detail


def test_ac11_summary_block_comes_first() -> None:
    detail = filter_log(pytest_log())

    assert lines_of(detail)[0].startswith("=") and "short test summary info" in lines_of(detail)[0]


@pytest.mark.parametrize(("count", "kept"), [(39, 39), (40, 40), (41, 40), (200, 40)])
def test_ac11_at_most_40_lines(count: int, kept: int) -> None:
    log = "\n".join(f"FAILED tests/test_a.py::test_{n}" for n in range(count))

    detail = filter_log(log)

    assert len(lines_of(detail)) == kept


def test_ac11_exactly_3000_characters_stay_whole() -> None:
    line = "Error: " + "x" * 68  # 75 characters; 40 lines with 39 line breaks = 3,039
    log = "\n".join([line] * 39 + ["Error: " + "y" * (3000 - 39 * 76 - 7)])

    detail = filter_log(log)

    assert len(log) == 3000
    assert detail == log


def test_ac11_more_than_3000_characters_are_cut() -> None:
    log = "Error: " + "z" * 2994  # 3,001 characters on one line

    detail = filter_log(log)

    assert len(detail) == 3000
    assert detail.endswith("…")


def test_ac11_log_without_error_lines_gives_its_last_40_lines() -> None:
    log = "\n".join(f"building module {n}" for n in range(100))

    detail = filter_log(log)

    assert lines_of(detail) == [f"building module {n}" for n in range(60, 100)]


def test_ac11_traceback_keeps_the_two_lines_after_it() -> None:
    log = 'start\nTraceback (most recent call last):\n  File "app.py", line 3\n    main()\nok\nend'

    detail = filter_log(log)

    assert lines_of(detail) == ["Traceback (most recent call last):", '  File "app.py", line 3', "    main()"]


# ---- AC-11 through the check that runs the project's command ----------------------------------------------------------


@pytest.fixture
async def office(tmp_path) -> AsyncIterator[Office]:
    o = Office(Settings(data_dir=tmp_path / "home"), runtime=FakeRuntime(scripts=[]))
    seed_db(o.settings.db_path)
    await o.open()
    yield o
    await o.close()


async def test_ac11_failed_repo_check_has_filtered_detail_and_full_log(office: Office, tmp_path: Path) -> None:
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "log.txt").write_text(pytest_log(), encoding="utf-8")
    (folder / "run.py").write_text("import sys\nprint(open('log.txt', encoding='utf-8').read())\nsys.exit(1)\n", encoding="utf-8")
    project = await office.projects.create("shop", path=str(folder), access=ProjectAccess.READ_ONLY)
    await office.projects.configure(project.id, profile={"build": [sys.executable, "run.py"]})
    ticket = await office.tickets.create("Giỏ hàng", description="x", project_id=project.id)
    await office.db.execute("UPDATE tickets SET stage = 'build', stage_template = 'code' WHERE id = ?", (ticket.id,))
    ticket = await office.tickets.get(ticket.id)
    run_id = "r-check-errors"
    await office.db.execute(
        "INSERT INTO runs(id, actor_id, kind, ticket_id, status, started_at) VALUES (?, ?, 'ticket', ?, 'running', ?)",
        (run_id, (await office.ensure_ai()).id, ticket.id, "2026-12-19T00:00:00Z"),
    )
    stage = await office.stages.stage_def(ticket)
    srun = await office.stages.ensure_run(ticket)

    [result] = await office.stages.checks.run(ticket, stage, srun, workspace=folder, run_id=run_id, only=["repo:build"])

    assert result.status == "failed"
    assert "test_total_vat" in result.detail and "test_refund_partial" in result.detail
    assert len(lines_of(result.detail)) <= 40 and len(result.detail) <= 3000
    full_log = office.settings.runs_dir / run_id / result.output_ref
    assert "test_checkout_200 PASSED" in full_log.read_text(encoding="utf-8")


# ---- AC-12: every failed check named, within 8,000 characters -------------------------------------------------------------


def failed_check(check_id: str, detail_chars: int, summary: str = "exit 1") -> dict[str, str]:
    return {"id": check_id, "summary": summary, "log": f"C:/office/runs/r-1/check-{check_id}.txt", "detail": "E" * detail_chars}


def test_ac12_four_checks_of_3000_characters_fit_in_8000() -> None:
    checks = [failed_check(name, 3000) for name in ("repo:test", "repo:lint", "repo:build", "tests_changed")]

    text = render_failed(checks)

    assert len(text) <= 8000
    assert [name for name in ("repo:test", "repo:lint", "repo:build", "tests_changed") if f"- {name}: exit 1" in text] == [
        "repo:test", "repo:lint", "repo:build", "tests_changed",
    ]  # fmt: skip
    assert "log: C:/office/runs/r-1/check-repo:lint.txt" in text


@pytest.mark.parametrize(("detail_chars", "whole"), [(7992, True), (7993, True), (7994, False)])
def test_ac12_total_limit_boundary(detail_chars: int, whole: bool) -> None:
    check = {"id": "c", "summary": "s", "detail": "E" * detail_chars}  # "- c: s" + line break = 7 characters

    text = render_failed([check])

    assert len(text) <= 8000
    assert (text == "- c: s\n" + "E" * detail_chars) is whole


def test_ac12_thirty_failed_checks_are_all_named() -> None:
    checks = [failed_check(f"rule:R-{n}", 3000, summary="R quy ước tên " * 8) for n in range(30)]

    text = render_failed(checks)

    assert len(text) <= 8000
    assert [n for n in range(30) if f"- rule:R-{n}:" in text] == list(range(30))


def test_ac12_short_detail_leaves_its_share_to_the_others() -> None:
    checks = [failed_check("repo:lint", 100), failed_check("repo:test", 7900)]

    text = render_failed(checks)

    assert "\n" + "E" * 100 + "\n" in text
    assert text.count("E") > 7500  # an even split would leave repo:test under 4,000
