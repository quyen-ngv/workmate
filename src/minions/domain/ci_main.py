"""A CI check on a project's main branch (AO-39): what its result calls for, given the open ticket already made for the
same repository + check. Many tests red in one job are one check, so one ticket.

The record is kept with that ticket (`work_products` kind `ci_main`, ref = `key`):
    red    the commits this check was red on, in the order they came: their count is "lần thứ N"
    flaky  the check passed on a re-run of one of those commits; the title says so
"""

from __future__ import annotations

from typing import Any

CREATE = "create"  # no open ticket for the check: a new quick ticket
COMMENT = "comment"  # red again on another commit: the open ticket gets a comment
FLAKY = "flaky"  # passed on a commit it was red on: the open ticket is marked flaky
NOTHING = "nothing"

FAILED = "failed"
PASSED = "passed"


def key(connection_id: str, repo: str, check: str) -> str:
    """Which check of which repository: the duplicate key."""
    return f"{connection_id}|{repo.lower()}|{check}"


def decide(record: dict[str, Any] | None, state: str, commit: str) -> str:
    """CREATE, COMMENT, FLAKY or NOTHING for a check in `state` on `commit`. `record`: that of the open ticket, None
    when there is none. A result already counted (the same delivery again, two events for one result) does nothing."""
    if state == FAILED:
        if record is None:
            return CREATE
        return NOTHING if commit in record["red"] else COMMENT
    if state == PASSED and record is not None and not record["flaky"] and commit in record["red"]:
        return FLAKY
    return NOTHING


def after(record: dict[str, Any] | None, step: str, commit: str) -> dict[str, Any]:
    """The record once `step` is done for `commit`."""
    if step == CREATE or record is None:
        return {"red": [commit], "flaky": False}
    if step == COMMENT:
        return {**record, "red": [*record["red"], commit]}
    if step == FLAKY:
        return {**record, "flaky": True}
    return dict(record)


def red_title(check: str, repo: str) -> str:
    return f"CI đỏ: {check} ({repo})"


def flaky_title(check: str, repo: str) -> str:
    return f"CI flaky: {check} ({repo})"
