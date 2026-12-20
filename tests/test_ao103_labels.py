"""AO-103: the labels the server builds for the ticket pane — where a review point is, the title of an AC [review]."""

from __future__ import annotations

import pytest

from minions.services.checks import review_acs
from minions.services.review import gate_items


def finding(**extra: object) -> dict[str, object]:
    return {"id": "F1", "severity": "medium", "file": "src/minions/services/claude_login.py", "claim": "Token cũ không bị xoá", **extra}


def test_ac6_review_point_with_a_line_shows_path_and_line() -> None:
    [item] = gate_items({"findings": [finding(line=12)]})

    assert item["where"] == "src/minions/services/claude_login.py:12"


@pytest.mark.parametrize("extra", [{"line": None}, {}], ids=["line_none", "no_line_key"])
def test_ac6_review_point_without_a_line_shows_only_the_path(extra: dict[str, object]) -> None:
    [item] = gate_items({"findings": [finding(**extra)]})

    assert item["where"] == "src/minions/services/claude_login.py"


def test_ac7_review_ac_title_leaves_out_the_id_and_the_tag() -> None:
    requirements = "- AC-15 [review]: Given ticket đến cổng PR When người duyệt xem Then có ảnh.\n  Cách kiểm: so ảnh\n"

    [item] = review_acs(requirements, "")

    assert (item["id"], item["title"]) == ("AC-15", "Given ticket đến cổng PR When người duyệt xem Then có ảnh.")


@pytest.mark.parametrize(
    ("line", "title"),
    [
        ("- AC-3 [ui] [review]: Given hộp thoại When mở Then vừa màn.", "Given hộp thoại When mở Then vừa màn."),
        ("- AC-3 [review] Given hộp thoại When mở Then vừa màn.", "Given hộp thoại When mở Then vừa màn."),
    ],
    ids=["two_tags", "no_colon"],
)
def test_ac7_review_ac_title_with_more_tags_or_no_colon_leaves_out_both(line: str, title: str) -> None:
    [item] = review_acs(line + "\n", "")

    assert item["title"] == title
