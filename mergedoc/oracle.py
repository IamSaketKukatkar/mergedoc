"""Independent checks of what a replicated list is supposed to guarantee.

Nothing here looks inside the CRDT. The inputs are things an outside
observer can record: for every element, which elements were directly to its
left and right when it was typed (its *left origin* and *right origin*), and
the order the elements ended up in.

``check_maximal_non_interleaving`` is Definition 4 of the Fugue paper,
including the exception from its Lemma 5:

1. Forward: if A is the left origin of B, and B is the first element in the
   list that has A as left origin, then B comes directly after A.
2. Backward: if B is the right origin of A, and A is the last element in the
   list that has B as right origin, then A comes directly before B, unless
   condition 1 makes that impossible (the Lemma 5 exception).
3. Tie-break: two elements with the same left origin and the same right
   origin appear in ID order.
"""

from __future__ import annotations

START = "start"
END = "end"


class Violation:
    """One broken guarantee, with enough detail to look at it by hand."""

    __slots__ = ("rule", "detail")

    def __init__(self, rule: str, detail: str) -> None:
        self.rule = rule
        self.detail = detail

    def __repr__(self) -> str:
        return f"{self.rule}: {self.detail}"


def check_maximal_non_interleaving(order, origins, check_ids: bool = True) -> list[Violation]:
    """Check Definition 4 on one list state.

    ``order`` is the element IDs in list order, deleted elements included.
    ``origins[id]`` is ``(left_origin, right_origin)`` using START / END for
    the two ends. ``check_ids=False`` skips rule 3, for algorithms that break
    ties in some other way.
    """
    out: list[Violation] = []
    pos = {eid: i for i, eid in enumerate(order)}
    pos[START] = -1
    pos[END] = len(order)

    first_with_left: dict = {}
    last_with_right: dict = {}
    same_origins: dict = {}
    for eid in order:
        left, right = origins[eid]
        first_with_left.setdefault(left, eid)
        last_with_right[right] = eid
        same_origins.setdefault((left, right), []).append(eid)

    # Rule 1: forward non-interleaving.
    for left, eid in first_with_left.items():
        if left in pos and pos[eid] != pos[left] + 1:
            out.append(
                Violation(
                    "forward",
                    f"{eid} was typed right after {left} and is the first such element, "
                    f"but {order[pos[left] + 1]} sits between them",
                )
            )

    # Rule 2: backward non-interleaving, with the Lemma 5 exception.
    def under(eid, ancestor) -> bool:
        """Is ``eid`` a descendant of ``ancestor`` in the left-origin tree?"""
        if ancestor == START:
            return True
        while eid != START:
            eid = origins[eid][0]
            if eid == ancestor:
                return True
        return False

    for right, eid in last_with_right.items():
        if right not in pos or pos[eid] + 1 == pos[right]:
            continue
        left = origins[eid][0]
        different_left = right == END or origins[right][0] != left
        excused = False
        if different_left and left in pos:
            for other in order[pos[left] + 1 : pos[right]]:
                if not under(other, left):
                    excused = True
                    break
        if not excused:
            between = order[pos[eid] + 1]
            out.append(
                Violation(
                    "backward",
                    f"{eid} was typed right before {right} and is the last such element, "
                    f"but {between} sits between them",
                )
            )

    # Rule 3: same origins on both sides -> ID order.
    if check_ids:
        for (left, right), group in same_origins.items():
            if group != sorted(group):
                out.append(
                    Violation(
                        "tie-break",
                        f"elements {group} share origins ({left}, {right}) but are not in ID order",
                    )
                )
    return out


def origins_for_insert(order, visible, index: int):
    """Left and right origin for an insert at visible ``index``.

    ``order`` is the full ID list (tombstones included) and ``visible`` the
    visible IDs, both read *before* the insert happens.
    """
    left = visible[index - 1] if index > 0 else START
    if left == START:
        right = order[0] if order else END
    else:
        at = order.index(left) + 1
        right = order[at] if at < len(order) else END
    return left, right


def is_subsequence(small, big) -> bool:
    """True if the items of ``small`` appear in ``big`` in the same order."""
    it = iter(big)
    return all(item in it for item in small)
