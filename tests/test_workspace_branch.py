"""The name of a ticket tree's branch (AO-12: branch_name moved from engine.workspace to domain.work)."""

from __future__ import annotations

import pytest

from minions.domain.work import Ticket, branch_name
from minions.engine import workspace


def test_ac3_branch_name_of_a_vietnamese_title_is_plain_ascii_cut_to_24() -> None:
    root = Ticket(id=12, key="AO-12", title="Rà soát và sửa cấu trúc code (AO-2)")

    name = branch_name(root)

    assert name == "t/ao-12-ra-soat-va-sua-cau-truc"


def test_ac3_branch_name_of_a_title_without_letters_is_work() -> None:
    root = Ticket(id=7, key="AO-7", title="!!!")

    name = branch_name(root)

    assert name == "t/ao-7-work"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Hoàn tiền đơn hàng lỗi a", "t/ao-3-hoan-tien-don-hang-loi-a"),
        ("Hoàn tiền đơn hàng nhầm x", "t/ao-3-hoan-tien-don-hang-nham"),
    ],
)
def test_ac3_branch_name_keeps_24_characters_and_drops_a_trailing_dash(title: str, expected: str) -> None:
    root = Ticket(id=3, key="AO-3", title=title)

    name = branch_name(root)

    assert name == expected


def test_ac3_branch_name_is_still_importable_from_engine_workspace() -> None:
    old_path = workspace.branch_name

    assert old_path is branch_name
