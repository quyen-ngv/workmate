"""Binding directives CD-n (AO-18): numbering and the answers in a stage_complete summary."""

from __future__ import annotations

import pytest

from mimions.domain.directives import Directive, number, render, unanswered

TWO = [Directive(1, "Owner", "duyệt cổng requirement", "không dùng prompt()"), Directive(2, "Lan", "duyệt cổng plan", "giữ API")]


@pytest.mark.parametrize("note", ["", "   ", "\n\t"])
def test_ac6_blank_note_is_no_directive(note: str) -> None:
    found = number([("Owner", "duyệt cổng requirement", note)])  # TC-11

    assert found == []


def test_ac6_written_note_becomes_cd_1() -> None:
    found = number([("Owner", "duyệt cổng requirement", "ô lý do inline")])  # TC-12

    assert [d.code for d in found] == ["CD-1"]


def test_ac6_blank_note_keeps_numbers() -> None:
    found = number([("Owner", "duyệt cổng requirement", "a"), ("Lan", "duyệt cổng plan", ""), ("Lan", "trả lại cổng build", "b")])

    assert [(d.code, d.by, d.text) for d in found] == [("CD-1", "Owner", "a"), ("CD-2", "Lan", "b")]  # TC-13


def test_ac6_no_directive_renders_no_block() -> None:
    block = render([], answer=True)

    assert block == ""


def test_ac10_lists_the_unanswered_one() -> None:
    left = unanswered(TWO, "Xong plan.\nCD-1: đã thêm form inline")  # TC-20

    assert left == ["CD-2"]


def test_ac10_empty_summary_lists_every_directive() -> None:
    left = unanswered(TWO, "")  # TC-21

    assert left == ["CD-1", "CD-2"]


@pytest.mark.parametrize(
    "summary",
    [
        "CD-1: đã thêm form inline\nCD-2: không có việc cần làm — chỉ chọn phương án",  # TC-22
        "  - CD-1: đã làm\n* CD-2: đã giữ API",  # TC-23
        "**CD-1:** đã làm\nCD-2: đã giữ API",
    ],
)
def test_ac11_every_answer_passes(summary: str) -> None:
    left = unanswered(TWO, summary)

    assert left == []


@pytest.mark.parametrize(
    ("summary", "left"),
    [
        ("CD-1:\nCD-2: ok", ["CD-1"]),  # TC-24
        ("CD-1: x\nCD-2: ok", []),  # TC-25
        ("CD-1:   \nCD-2: ok", ["CD-1"]),  # TC-26
        ("CD-12: ok\nCD-2: ok", ["CD-1"]),  # TC-27
        ("Đã làm CD-1: ok\nCD-2: ok", ["CD-1"]),  # the answer starts its own line
    ],
)
def test_ac12_answer_needs_content(summary: str, left: list[str]) -> None:
    assert unanswered(TWO, summary) == left


def test_ac13_no_directive_nothing_to_answer() -> None:
    left = unanswered([], "Xong bước build.")  # TC-28

    assert left == []


def test_ac1_render_names_code_author_source_text() -> None:
    block = render(TWO, answer=True)

    assert '- CD-1 · Owner · duyệt cổng requirement: "không dùng prompt()"' in block


def test_ac10_render_with_check_says_how_to_answer() -> None:
    block = render(TWO, answer=True)

    assert '"CD-n: không có việc cần làm — <lý do>". Check gate_notes_addressed' in block


def test_ac10_render_without_check_has_no_answer_line() -> None:
    block = render(TWO, answer=False)

    assert "gate_notes_addressed" not in block
