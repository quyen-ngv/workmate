"""AO-39: what a CI result on the main branch calls for, given the record of the open ticket for the same repo + check."""

from __future__ import annotations

from minions.domain import ci_main


def test_ao39_ac3_red_on_another_commit_of_an_open_ticket_is_a_comment() -> None:
    record = {"red": ["c1"], "flaky": False}

    step = ci_main.decide(record, "failed", "c2")

    assert step == ci_main.COMMENT


def test_ao39_ac3_comment_adds_the_commit_to_the_record() -> None:
    record = {"red": ["c1"], "flaky": False}

    after = ci_main.after(record, ci_main.COMMENT, "c2")

    assert after == {"red": ["c1", "c2"], "flaky": False}


def test_ao39_ac4_red_without_an_open_ticket_creates_one() -> None:
    step = ci_main.decide(None, "failed", "c1")

    assert step == ci_main.CREATE


def test_ao39_ac4_created_record_holds_the_red_commit() -> None:
    after = ci_main.after(None, ci_main.CREATE, "c1")

    assert after == {"red": ["c1"], "flaky": False}


def test_ao39_ac5_pass_on_a_red_commit_is_flaky() -> None:
    record = {"red": ["c1"], "flaky": False}

    step = ci_main.decide(record, "passed", "c1")

    assert step == ci_main.FLAKY


def test_ao39_ac5_flaky_is_kept_in_the_record() -> None:
    record = {"red": ["c1"], "flaky": False}

    after = ci_main.after(record, ci_main.FLAKY, "c1")

    assert after == {"red": ["c1"], "flaky": True}


def test_ao39_ac5_second_pass_after_flaky_does_nothing() -> None:
    record = {"red": ["c1"], "flaky": True}

    step = ci_main.decide(record, "passed", "c1")

    assert step == ci_main.NOTHING


def test_ao39_ac5_pass_on_a_commit_never_red_does_nothing() -> None:
    record = {"red": ["c1"], "flaky": False}

    step = ci_main.decide(record, "passed", "c2")

    assert step == ci_main.NOTHING


def test_ao39_ac5_pass_without_an_open_ticket_does_nothing() -> None:
    step = ci_main.decide(None, "passed", "c1")

    assert step == ci_main.NOTHING


def test_ao39_ac6_red_again_on_the_same_commit_does_nothing() -> None:
    record = {"red": ["c1"], "flaky": False}

    step = ci_main.decide(record, "failed", "c1")

    assert step == ci_main.NOTHING


def test_ao39_ac6_running_check_does_nothing() -> None:
    step = ci_main.decide(None, "running", "c1")

    assert step == ci_main.NOTHING


def test_ao39_ac1_title_names_the_check_and_the_repo() -> None:
    assert ci_main.red_title("CI / test", "acme/shop") == "CI đỏ: CI / test (acme/shop)"


def test_ao39_ac5_flaky_title_names_the_check_and_the_repo() -> None:
    assert ci_main.flaky_title("CI / test", "acme/shop") == "CI flaky: CI / test (acme/shop)"


def test_ao39_ac1_key_ignores_the_case_of_the_repo() -> None:
    assert ci_main.key("gh", "Acme/Shop", "CI / test") == ci_main.key("gh", "acme/shop", "CI / test")
