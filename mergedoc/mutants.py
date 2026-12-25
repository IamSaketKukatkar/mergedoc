"""Planted bugs ("mutants") that the simulator has to catch.

A test suite that never fails proves little: maybe the code is right, maybe
the checks are blind. Each mutant here swaps one small piece of the real
implementation for a plausible mistake. The simulator is then run against
the broken build, and it must report a failure. If a mutant survives, the
checks have a hole.

Every mutant is a context manager that patches one method and puts the
original back afterwards, so the bugs never exist outside a ``with`` block.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

from . import encoding
from .doc import Doc
from .encoding import R_INC
from .sequence import Sequence
from .sim import PROFILES, run_seed
from .types import K_COUNTER, Map, ORSet


@contextlib.contextmanager
def _patched(owner, name: str, replacement):
    original = getattr(owner, name)
    setattr(owner, name, replacement)
    try:
        yield
    finally:
        setattr(owner, name, original)


def _id_order_only(self, head, sibs) -> int:
    key = (head.rid, head.seq)
    for i, sib in enumerate(sibs):
        if key < (sib.rid, sib.seq):
            return i
    return len(sibs)


def _arrival_order(self, head, sibs) -> int:
    return len(sibs)


@contextlib.contextmanager
def _arrival_order_both():
    with (
        _patched(Sequence, "_left_sibling_index", _arrival_order),
        _patched(Sequence, "_right_sibling_index", _arrival_order),
    ):
        yield


def _clock_only(self, new, old) -> bool:
    return new.lamport > old.lamport


_real_remove = ORSet._remove


def _remove_by_value(self, item) -> bool:
    changed = _real_remove(self, item)
    for other in list(self._adds.get((type(item.elem).__name__, item.elem), ())):
        _real_remove(self, other)
    return changed


def _forget_early_delete(self, rid, start, end) -> None:
    return None


_real_encode_update = Doc.encode_update


def _off_by_one(self, since=None):
    if since is None:
        return _real_encode_update(self)
    if not isinstance(since, dict):
        since = encoding.decode_state_vector(since)
    starts = {rid: (since[rid] + 1 if rid in since else 0) for rid in self._log}
    return encoding.encode_update(self, starts, self.delete_set())


def _always_right(self, left) -> bool:
    return True


_real_offer = Doc._offer


def _count_twice(self, rec) -> None:
    if rec.kind == R_INC and rec.seq < len(self._log.get(rec.rid, ())):
        self._target(rec.cid, K_COUNTER).value += rec.value  # duplicate applied again
        return
    _real_offer(self, rec)


_real_integrate = Doc._integrate


def _clock_not_merged(self, rec) -> None:
    clock = self.lamport
    _real_integrate(self, rec)
    self.lamport = clock


@dataclass(frozen=True)
class Mutant:
    name: str
    bug: str
    patch: object  # zero-argument callable returning a context manager


MUTANTS = [
    Mutant(
        "plain-fugue-order",
        "right siblings ordered by ID only (plain Fugue instead of FugueMax)",
        lambda: _patched(Sequence, "_right_sibling_index", _id_order_only),
    ),
    Mutant(
        "arrival-order",
        "concurrent siblings kept in the order they happened to arrive",
        _arrival_order_both,
    ),
    Mutant(
        "no-left-children",
        "insert always hangs the new element to the right of its left neighbour",
        lambda: _patched(Sequence, "_use_right_child", _always_right),
    ),
    Mutant(
        "early-delete-dropped",
        "a delete that arrives before its target is thrown away instead of kept",
        lambda: _patched(Doc, "_buffer_delete", _forget_early_delete),
    ),
    Mutant(
        "sync-off-by-one",
        "delta sync sends items after the peer's count plus one",
        lambda: _patched(Doc, "encode_update", _off_by_one),
    ),
    Mutant(
        "lww-no-tiebreak",
        "map compares clocks only, so equal clocks go to whoever arrived first",
        lambda: _patched(Map, "_wins", _clock_only),
    ),
    Mutant(
        "clock-not-merged",
        "a replica does not advance its clock when it sees a remote map write",
        lambda: _patched(Doc, "_integrate", _clock_not_merged),
    ),
    Mutant(
        "remove-by-value",
        "set removal also removes additions the remover had not seen",
        lambda: _patched(ORSet, "_remove", _remove_by_value),
    ),
    Mutant(
        "duplicate-increment",
        "a counter increment delivered twice is counted twice",
        lambda: _patched(Doc, "_offer", _count_twice),
    ),
]


def find(name: str) -> Mutant:
    for mutant in MUTANTS:
        if mutant.name == name:
            return mutant
    raise KeyError(name)


def hunt(mutant: Mutant, max_seeds: int) -> dict:
    """Run seeds 0, 1, 2, ... (each in both network profiles) until one fails."""
    runs = 0
    with mutant.patch():
        for seed in range(max_seeds):
            for profile, config in PROFILES.items():
                runs += 1
                result = run_seed(seed, config)
                if not result.ok:
                    first = result.failures[0]
                    return {
                        "mutant": mutant.name,
                        "bug": mutant.bug,
                        "caught": True,
                        "seed": seed,
                        "profile": profile,
                        "runs": runs,
                        "check": first.check,
                        "step": first.step,
                        "detail": first.detail,
                    }
    return {
        "mutant": mutant.name,
        "bug": mutant.bug,
        "caught": False,
        "seed": None,
        "profile": None,
        "runs": runs,
        "check": None,
        "step": None,
        "detail": "",
    }
