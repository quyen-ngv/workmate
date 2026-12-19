"""Binding directives CD-n (AO-18): numbering and the answers in a stage_complete summary."""

from __future__ import annotations

import pytest

from mimions.domain.directives import Directive, number, render, unanswered

TWO = [Directive(1, "Owner", "duyệt cổng requirement", "không dùng prompt()"), Directive(2, "Lan", "duyệt cổng plan", "giữ API")]


def test_ac6_blank_note_is_no_directive() -> None:
    assert number([("Owner", "duyệt cổng requirement", "   ")]) == []  # TC-11
    assert [d.code for d in number([("Owner", "duyệt cổng requirement", "x")])] == ["CD-1"]  # TC-12
    assert render([], answer=True) == ""


def test_ac6_blank_note_keeps_numbers() -> None:
    found = number([("Owner", "duyệt cổng requirement", "a"), ("Lan", "duyệt cổng plan", ""), ("Lan", "trả lại cổng build", "b")])
    assert [(d.code, d.by, d.text) for d in found] == [("CD-1", "Owner", "a"), ("CD-2", "Lan", "b")]  # TC-13


def test_ac10_lists_the_unanswered_one() -> None:
    assert unanswered(TWO, "Xong plan.\nCD-1: đã thêm form inline") == ["CD-2"]  # TC-20
    assert unanswered(TWO, "") == ["CD-1", "CD-2"]  # TC-21


def test_ac11_every_answer_passes() -> None:
    summary = "CD-1: đã thêm form inline\nCD-2: không có việc cần làm — chỉ chọn phương án"
    assert unanswered(TWO, summary) == []  # TC-22
    assert unanswered(TWO, "  - CD-1: đã làm\n* CD-2: ok") == []  # TC-23
    assert unanswered(TWO, "**CD-1:** đã làm\nCD-2: ok") == []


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
    assert unanswered([], "bất kỳ") == []  # TC-28


def test_ac1_render_names_code_author_source_text() -> None:
    block = render(TWO, answer=True)
    assert '- CD-1 · Owner · duyệt cổng requirement: "không dùng prompt()"' in block
    assert "CD-n: không có việc cần làm" in block and "gate_notes_addressed" in block
    assert "gate_notes_addressed" not in render(TWO, answer=False)
