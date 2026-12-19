"""A project's queue (AO-15), read from its open `queue` edges: who runs first, and where each waiting ticket stands.

Edges are (waiting ticket id, ticket in front id), both open. The head of a chain waits for nobody (it runs, or waits
for a person); the ticket waiting right behind it is #1."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def positions(edges: Iterable[tuple[int, int]]) -> dict[int, tuple[int, int]]:
    """{waiting ticket id: (head id, N)}. A ticket waiting for several tickets stands behind the farthest one; a ticket
    on a cycle (a broken chain) is left out rather than hang."""
    fronts: dict[int, list[int]] = {}
    for ticket_id, front_id in edges:
        fronts.setdefault(ticket_id, []).append(front_id)
    found: dict[int, tuple[int, int] | None] = {}

    def walk(ticket_id: int, seen: frozenset[int]) -> tuple[int, int] | None:
        if ticket_id in found:
            return found[ticket_id]
        if ticket_id in seen:
            return None
        if ticket_id not in fronts:
            return (ticket_id, 0)  # a head
        best: tuple[int, int] | None = None
        for front_id in fronts[ticket_id]:
            got = walk(front_id, seen | {ticket_id})
            if got is None:
                best = None
                break
            if best is None or got[1] + 1 > best[1]:
                best = (got[0], got[1] + 1)
        found[ticket_id] = best
        return best

    out: dict[int, tuple[int, int]] = {}
    for ticket_id in fronts:
        got = walk(ticket_id, frozenset())
        if got is not None:
            out[ticket_id] = got
    return out


def order_board(items: list[dict[str, Any]], where: dict[int, tuple[int, int]]) -> list[dict[str, Any]]:
    """The sidebar order: tickets not in line keep their order; then each chain together, #1, #2…, the chains in the
    order of their heads above (a head off the board puts its chain last)."""
    rest = [i for i in items if i.get("queue_position") is None or i["id"] not in where]
    queued = [i for i in items if i.get("queue_position") is not None and i["id"] in where]
    rank = {i["id"]: n for n, i in enumerate(rest)}

    def key(item: dict[str, Any]) -> tuple[int, int, int, int]:
        head, n = where[item["id"]]
        return (rank.get(head, len(rest)), head, n, item["id"])

    return rest + sorted(queued, key=key)
