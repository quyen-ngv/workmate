"""AO-26: the CI status of a commit and what a red one calls for (domain/ci.py)."""

from __future__ import annotations

import pytest

from minions.domain import ci


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        ([], ci.NONE),
        (["failed", "running"], ci.RED),
        (["passed", "running"], ci.RUNNING),
        (["passed", "passed"], ci.GREEN),
        (["passed", "failed", "passed"], ci.RED),
    ],
)
def test_ac9_ci_status_of_a_commit_from_its_checks(states: list[str], expected: str) -> None:
    assert ci.summarize(states) == expected


def test_ac9_no_ci_never_wakes() -> None:
    assert ci.next_step({}, "a1b2c3", ci.NONE) == ci.NOTHING


def test_ac4_same_red_commit_seen_again_does_nothing() -> None:
    state = ci.record({}, "a1b2c3", ci.RED, ["pytest"], ci.WAKE, at="2026-12-20T00:00:00")

    assert ci.next_step(state, "a1b2c3", ci.RED) == ci.NOTHING


def test_ac4_new_red_commit_after_a_round_wakes_again() -> None:
    state = ci.record({}, "a1b2c3", ci.RED, ["pytest"], ci.WAKE, at="2026-12-20T00:00:00")

    assert ci.next_step(state, "d4e5f6", ci.RED) == ci.WAKE


def test_ac4_red_after_running_on_the_same_commit_wakes() -> None:
    state = ci.record({}, "a1b2c3", ci.RUNNING, [], ci.NOTHING, at="2026-12-20T00:00:00")

    assert ci.next_step(state, "a1b2c3", ci.RED) == ci.WAKE


def test_ac5_red_commit_after_two_rounds_asks_a_person() -> None:
    state = {"rounds": [{"commit": "c1"}, {"commit": "c2"}], "red_commit": "c2"}

    assert ci.next_step(state, "c3", ci.RED) == ci.CARD


def test_ac5_second_red_commit_is_still_a_round() -> None:
    state = {"rounds": [{"commit": "c1"}], "red_commit": "c1"}

    assert ci.next_step(state, "c2", ci.RED) == ci.WAKE


def test_ac5_red_commit_while_a_card_waits_does_nothing() -> None:
    state = {"rounds": [{"commit": "c1"}, {"commit": "c2"}], "red_commit": "c3", "waiting": True}

    assert ci.next_step(state, "c4", ci.RED) == ci.NOTHING


def test_ac7_red_commit_after_people_took_over_does_nothing() -> None:
    state = {"rounds": [{"commit": "c1"}, {"commit": "c2"}], "red_commit": "c3", "people": True}

    assert ci.next_step(state, "c4", ci.RED) == ci.NOTHING


def test_ac11_view_before_the_first_look_is_no_ci_with_zero_rounds() -> None:
    assert ci.view({}) == {"status": "none", "commit": "", "failed": [], "rounds": 0, "limit": 2, "waiting": False, "people": False}
