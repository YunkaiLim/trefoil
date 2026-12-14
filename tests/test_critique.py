"""Findings of the critique pass (issue #11): each test failed before its fix.

The findings table is in the pull request and in docs/STATUS.md."""

from __future__ import annotations

import sys

from trefoil import ordering

from test_governor import FakePueue, governor
from test_ordering import card


# -- C1: cycles in after lists ------------------------------------------------------------------


def test_every_member_of_a_cycle_is_found():
    # 1 -> 3 -> 1 and 1 -> 2 -> 3 -> 1: task 2 lies on the second cycle
    cycles = ordering.find_cycles({1: [3, 2], 2: [3], 3: [1]})
    assert set(cycles) == {1, 2, 3}
    assert cycles[2] == (2, 3, 1, 2)


def test_a_task_on_a_cycle_is_skipped_with_the_cycle(root, clock):
    pueue = FakePueue(clock)
    pueue.add(1, folder=card(root, "a", {"after": [3, 2]}), root=root)
    pueue.add(2, folder=card(root, "b", {"after": [3]}), root=root)
    pueue.add(3, folder=card(root, "c", {"after": [1]}), root=root)
    result = governor(root, clock, pueue, lanes={"codex": {"max_parallel": 4}}).tick("shadow")
    assert result.decision(2).reasons[0].startswith("after: cycle #2 -> #3 -> #1 -> #2")


def test_a_long_after_chain_does_not_hit_the_recursion_limit():
    length = sys.getrecursionlimit() * 3
    chain = {n: [n + 1] for n in range(length)}
    assert ordering.find_cycles(chain) == {}
    chain[length] = [0]  # close it into one long cycle
    cycles = ordering.find_cycles(chain)
    assert len(cycles) == length + 1 and cycles[0][0] == cycles[0][-1] == 0
