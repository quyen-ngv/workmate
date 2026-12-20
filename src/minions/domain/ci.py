"""CI of a pull request's head commit at stage pr (AO-26): one status out of the host's checks, and what a red one calls
for. A round is a red CI on a new head commit the AI is woken for; after MAX_ROUNDS a card asks a person instead.

The state lives in `stage_runs.ci_json` of the stage pr run, so a reopened stage pr starts from {} (0 rounds):
    commit      the head commit seen last; status, failed: its CI and the names of its red checks
    red_commit  the last head commit whose red CI was dealt with: the same commit, still red, does nothing again
    rounds      [{commit, at}] the AI was woken for
    waiting     a card waits for a person; people: a person chose to handle red CI themselves for this run
"""

from __future__ import annotations

from typing import Any

GREEN = "green"
RED = "red"
RUNNING = "running"
NONE = "none"  # the commit has no check or build at all

MAX_ROUNDS = 2

WAKE = "wake"
CARD = "card"
NOTHING = "nothing"


def summarize(states: list[str]) -> str:
    """The CI of a commit from the states of its checks (passed | failed | running)."""
    if not states:
        return NONE
    if "failed" in states:
        return RED
    if "running" in states:
        return RUNNING
    return GREEN


def next_step(state: dict[str, Any], head: str, status: str) -> str:
    """WAKE, CARD or NOTHING for the CI `status` of commit `head`, given what this stage run already did."""
    if status != RED or not head or state.get("red_commit") == head:
        return NOTHING
    if state.get("people") or state.get("waiting"):
        return NOTHING
    if len(state.get("rounds") or []) < MAX_ROUNDS:
        return WAKE
    return CARD


def record(state: dict[str, Any], head: str, status: str, failed: list[str], step: str, *, at: str) -> dict[str, Any]:
    """The state after one look at the CI of `head` and the step taken for it."""
    new = {**state, "commit": head, "status": status, "failed": failed}
    if status == RED and head:
        new["red_commit"] = head
    if step == WAKE:
        new["rounds"] = [*(state.get("rounds") or []), {"commit": head, "at": at}]
    if step == CARD:
        new["waiting"] = True
    return new


def give_round(state: dict[str, Any], commit: str, *, at: str) -> dict[str, Any]:
    """A person gave the AI one more round for the red CI of `commit` (the card's first button)."""
    return {**state, "waiting": False, "rounds": [*(state.get("rounds") or []), {"commit": commit, "at": at}]}


def take_over(state: dict[str, Any]) -> dict[str, Any]:
    """A person handles red CI themselves for the rest of this stage run (the card's second button)."""
    return {**state, "waiting": False, "people": True}


def view(state: dict[str, Any]) -> dict[str, Any]:
    """What the ticket page shows: the status (NONE before the first look), the red checks, rounds used of MAX_ROUNDS."""
    return {
        "status": state.get("status") or NONE,
        "commit": state.get("commit") or "",
        "failed": list(state.get("failed") or []),
        "rounds": len(state.get("rounds") or []),
        "limit": MAX_ROUNDS,
        "waiting": bool(state.get("waiting")),
        "people": bool(state.get("people")),
    }
