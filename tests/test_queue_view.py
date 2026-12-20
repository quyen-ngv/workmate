"""AO-15: the project queue read from its open `queue` edges: position in line and the sidebar order."""

from __future__ import annotations

from minions.domain.queue import order_board, positions

# H ← A ← B ← C: A waits for H, B for A, C for B (edges are (waiting ticket, ticket in front))
CHAIN = [(2, 1), (3, 2), (4, 3)]


def test_ac1_positions_count_from_the_head() -> None:
    assert positions(CHAIN) == {2: (1, 1), 3: (1, 2), 4: (1, 3)}


def test_ac1_positions_one_waiting_ticket() -> None:
    assert positions([(2, 1)]) == {2: (1, 1)}
    assert positions([]) == {}


def test_ac1_positions_two_chains_count_apart() -> None:
    assert positions([(11, 10), (12, 11), (21, 20)]) == {11: (10, 1), 12: (10, 2), 21: (20, 1)}


def test_ac1_positions_cycle_is_not_a_queue() -> None:
    got = positions([(2, 1), (3, 4), (4, 3)])
    assert got == {2: (1, 1)}


def test_ac1_positions_many_fronts_take_the_farthest() -> None:
    # 4 waits for both 2 (#1) and 3 (#2): it runs after the last of them
    assert positions([(2, 1), (3, 2), (4, 2), (4, 3)])[4] == (1, 3)


def items(*ids: int) -> list[dict]:
    return [{"id": i} for i in ids]


def test_ac1_order_board_queue_after_the_rest_in_line_order() -> None:
    pos = positions(CHAIN)
    board = [{"id": 4, "queue_position": 3}, {"id": 9, "queue_position": None}, {"id": 2, "queue_position": 1},
             {"id": 1, "queue_position": None}, {"id": 3, "queue_position": 2}]  # fmt: skip
    assert [i["id"] for i in order_board(board, pos)] == [9, 1, 2, 3, 4]


def test_ac1_order_board_chains_follow_their_heads() -> None:
    pos = positions([(11, 10), (12, 11), (21, 20)])
    board = [{"id": 12, "queue_position": 2}, {"id": 21, "queue_position": 1}, {"id": 20, "queue_position": None},
             {"id": 11, "queue_position": 1}, {"id": 10, "queue_position": None}]  # fmt: skip
    # head 20 comes before head 10 in the running part, so its chain comes first; each chain stays together
    assert [i["id"] for i in order_board(board, pos)] == [20, 10, 21, 11, 12]


def test_ac1_order_board_without_queue_keeps_order() -> None:
    board = [{"id": 5, "queue_position": None}, {"id": 3, "queue_position": None}]
    assert order_board(board, {}) == board
