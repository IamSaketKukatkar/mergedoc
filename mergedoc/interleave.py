"""Interleaving experiments: the same edits fed to different list CRDTs.

Two things live here:

* :func:`shopping_list_demo` replays Figure 2 of the Fugue paper: two people
  each *prepend* items to a shared list while offline. An algorithm with
  backward interleaving can shuffle the two people's items together.
* :func:`run_trials` generates random "several people type runs at the same
  spot" sessions and counts how often each algorithm breaks each rule of
  maximal non-interleaving (see oracle.py).

Three algorithms are compared: mergedoc's FugueMax, the same code with the
sibling order of plain Fugue planted as a bug, and a textbook RGA.
"""

from __future__ import annotations

import random

from .doc import Doc
from .oracle import check_maximal_non_interleaving, origins_for_insert


class FugueMaxList:
    """Adapter that gives a mergedoc Array the same tiny interface as RgaList."""

    def __init__(self, rid: int) -> None:
        self.doc = Doc(rid)
        self.arr = self.doc.get_array("list")
        self._out: list[bytes] = []
        self.doc.on_update(self._out.append)

    def insert(self, index: int, value):
        self.arr.insert(index, [value])
        return self._out.pop()

    def delete(self, index: int):
        self.arr.delete(index)
        return self._out.pop()

    def apply(self, op) -> bool:
        self.doc.apply_update(op)
        return True

    def order(self) -> list:
        return self.arr.ids(include_deleted=True)

    def visible(self) -> list:
        return self.arr.ids()

    def values(self) -> list:
        return self.arr.to_list()


class Session:
    """A handful of replicas of one algorithm plus the bookkeeping to check them."""

    def __init__(self, factory, replicas: int) -> None:
        self.replicas = [factory(i + 1) for i in range(replicas)]
        self.history: list[list] = [[] for _ in range(replicas)]  # ops in the order applied
        self.seen: list[set] = [set() for _ in range(replicas)]
        self.origins: dict = {}
        self._next_op = 0

    def insert(self, who: int, index: int, value) -> None:
        rep = self.replicas[who]
        left, right = origins_for_insert(rep.order(), rep.visible(), index)
        before = set(rep.order())
        op = rep.insert(index, value)
        (new_id,) = set(rep.order()) - before
        self.origins[new_id] = (left, right)
        self._record(who, op)

    def delete(self, who: int, index: int) -> None:
        self._record(who, self.replicas[who].delete(index))

    def _record(self, who: int, op) -> None:
        self._next_op += 1
        self.history[who].append((self._next_op, op))
        self.seen[who].add(self._next_op)

    def sync(self, src: int, dst: int) -> None:
        """Give ``dst`` every op ``src`` has, in the order ``src`` applied them."""
        for number, op in self.history[src]:
            if number not in self.seen[dst]:
                if not self.replicas[dst].apply(op):  # pragma: no cover - order is causal
                    raise AssertionError("op applied before something it depends on")
                self.history[dst].append((number, op))
                self.seen[dst].add(number)

    def sync_all(self) -> None:
        n = len(self.replicas)
        for _ in range(2):
            for a in range(n):
                for b in range(n):
                    if a != b:
                        self.sync(a, b)

    def check(self, check_ids: bool) -> tuple[bool, list]:
        orders = [rep.order() for rep in self.replicas]
        converged = all(order == orders[0] for order in orders)
        return converged, check_maximal_non_interleaving(orders[0], self.origins, check_ids)


def shopping_list_demo(factory) -> list:
    """Figure 2 of the paper: two offline users each prepend three items."""
    session = Session(factory, 2)
    for item in ("milk", "eggs", "bread"):  # user 1 ends up with bread, eggs, milk
        session.insert(0, 0, item)
    for item in ("apples", "pears", "plums"):  # user 2: plums, pears, apples
        session.insert(1, 0, item)
    session.sync_all()
    return session.replicas[0].values()


def random_session(factory, seed: int, replicas: int = 3, rounds: int = 4) -> Session:
    """Random bursts of forward and backward typing with partial syncs between."""
    rng = random.Random(seed)
    session = Session(factory, replicas)
    label = 0
    for _ in range(rounds):
        for who in range(replicas):
            rep = session.replicas[who]
            size = len(rep.visible())
            index = rng.choice([0, size, rng.randint(0, size)])
            style = rng.choice(["forward", "backward", "single", "delete"])
            if style == "delete":
                if size:
                    session.delete(who, rng.randrange(size))
                continue
            for k in range(1 if style == "single" else rng.randint(2, 4)):
                label += 1
                session.insert(who, index + (k if style == "forward" else 0), label)
        for _ in range(rng.randint(0, replicas)):
            a, b = rng.sample(range(replicas), 2)
            session.sync(a, b)
    session.sync_all()
    return session


def run_trials(factory, seeds: int, check_ids: bool = True, first_seed: int = 0) -> dict:
    """Run ``seeds`` random sessions and count what went wrong."""
    result = {
        "sessions": seeds,
        "diverged": 0,
        "forward": 0,
        "backward": 0,
        "tie-break": 0,
        "first_bad_seed": None,
    }
    for seed in range(first_seed, first_seed + seeds):
        session = random_session(factory, seed)
        converged, violations = session.check(check_ids)
        rules = {v.rule for v in violations}
        if not converged:
            result["diverged"] += 1
        for rule in rules:
            result[rule] += 1
        if (rules or not converged) and result["first_bad_seed"] is None:
            result["first_bad_seed"] = seed
    return result
