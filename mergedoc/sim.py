"""Deterministic simulator: many replicas, a hostile network, and checks.

One *seed* is one complete story. A seeded random generator decides every
step: who edits what, which messages are delayed, duplicated, reordered or
lost, when the network splits into islands, when two replicas run a
state-vector sync, and when a replica is saved to bytes and loaded back.
The same seed always produces the same story, so any failure can be replayed.

While the story runs, the simulator keeps its own plain-Python record of
what *should* be true (which characters were typed and deleted, every
counter increment, every set add/remove, every map write). At the end the
network is healed, everyone syncs, and the replicas are compared with each
other and with that record:

* **convergence**: every replica has the same content and byte-identical
  snapshots;
* **strong eventual consistency along the way**: whenever two replicas have
  applied the same items and deletions, they are equal right then;
* **intention preservation**: a local edit has exactly its obvious local
  effect; nothing typed is lost or duplicated; nothing deleted comes back;
  the list order never changes once decided; and the text satisfies
  *maximal non-interleaving* (oracle.py);
* **type semantics**: counter = sum of increments, set = add-wins, map =
  highest (clock, replica) wins;
* **internal invariants** and snapshot round-trips.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .doc import Doc
from .oracle import check_maximal_non_interleaving, is_subsequence, origins_for_insert
from .sequence import DELETED
from .types import Counter

KEYS = ("title", "owner", "status", "hits")
ELEMENTS = ("red", "green", "blue", 1, 2, True, None)
ALPHABET = "abcdefghijklmnopqrstuvwxyz"


@dataclass
class SimConfig:
    replicas: int = 3
    steps: int = 160
    loss: float = 0.05  # chance a message is silently dropped
    duplicate: float = 0.10  # chance a message is delivered twice
    max_delay: int = 10  # messages arrive 0..max_delay steps late, so they reorder
    partition: float = 0.03  # chance per step that the network splits
    heal: float = 0.06  # chance per step that a split heals
    sync: float = 0.04  # chance per step of a pairwise state-vector sync
    reload: float = 0.015  # chance per step that a replica is saved and reloaded
    audit_every: int = 20  # steps between mid-run consistency audits

    @property
    def reliable(self) -> bool:
        """True if no message is ever lost (they may still be late or repeated)."""
        return self.loss == 0 and self.partition == 0 and self.reload == 0


# "lossy" is the hostile default. "reorder" never loses a message but delays
# and repeats them more, and never runs a repair sync: there the live updates
# alone must be enough, which is what exercises the out-of-order buffers.
PROFILES = {
    "lossy": SimConfig(),
    "reorder": SimConfig(
        loss=0.0, duplicate=0.25, max_delay=30, partition=0.0, heal=0.0, sync=0.0, reload=0.0
    ),
}


@dataclass
class Failure:
    check: str
    detail: str
    step: int

    def __str__(self) -> str:
        return f"[{self.check}] at step {self.step}: {self.detail}"


@dataclass
class SimResult:
    seed: int
    failures: list[Failure] = field(default_factory=list)
    edits: int = 0
    sent: int = 0
    delivered: int = 0
    dropped: int = 0
    duplicated: int = 0
    partitions: int = 0
    syncs: int = 0
    reloads: int = 0

    @property
    def ok(self) -> bool:
        return not self.failures


class Simulation:
    def __init__(self, seed: int, config: SimConfig | None = None) -> None:
        self.cfg = config or SimConfig()
        self.rng = random.Random(seed)
        self.result = SimResult(seed)
        self.step = 0
        n = self.cfg.replicas
        self.docs = [Doc(i + 1) for i in range(n)]
        for i, doc in enumerate(self.docs):
            doc.on_update(self._sender(i))
        self.in_flight: list[tuple[int, int, int, bytes]] = []  # (due, order, dst, data)
        self._order = 0
        self.island = [0] * n  # replicas talk only to others on the same island
        # The simulator's own record of what happened.
        self.origins: dict[str, dict] = {"text": {}, "list": {}}
        self.values: dict[str, dict] = {"text": {}, "list": {}}
        self.deleted: dict[str, set] = {"text": set(), "list": set()}
        self.order_samples: dict[str, list] = {"text": [], "list": []}
        self.counter_total = 0
        self.nested_totals: dict[tuple, int] = {}
        self.set_adds: dict[tuple, object] = {}
        self.set_removed: set = set()
        self.map_writes: dict[str, list] = {}
        self.cursor = [0] * n

    # ------------------------------------------------------------- network

    def _sender(self, src: int):
        def send(data: bytes) -> None:
            cfg = self.cfg
            rng = self.rng
            for dst in range(cfg.replicas):
                if dst == src:
                    continue
                self.result.sent += 1
                if self.island[src] != self.island[dst] or rng.random() < cfg.loss:
                    self.result.dropped += 1
                    continue
                self._enqueue(dst, data)
                if rng.random() < cfg.duplicate:
                    self.result.duplicated += 1
                    self._enqueue(dst, data)

        return send

    def _enqueue(self, dst: int, data: bytes) -> None:
        self._order += 1
        due = self.step + self.rng.randint(0, self.cfg.max_delay)
        self.in_flight.append((due, self._order, dst, data))

    def _deliver(self, everything: bool = False) -> None:
        due = [m for m in self.in_flight if everything or m[0] <= self.step]
        if not due:
            return
        self.in_flight = [m for m in self.in_flight if not (everything or m[0] <= self.step)]
        self.rng.shuffle(due)
        for _, _, dst, data in due:
            self.docs[dst].apply_update(data)
            self.result.delivered += 1

    def _pair_sync(self, a: int, b: int) -> None:
        """Two-way sync: swap state vectors, send each other what is missing."""
        da, db = self.docs[a], self.docs[b]
        to_b = da.encode_update(db.encode_state_vector())
        to_a = db.encode_update(da.encode_state_vector())
        db.apply_update(to_b)
        da.apply_update(to_a)
        self.result.syncs += 1

    def _reload(self, who: int) -> None:
        old = self.docs[who]
        data = old.save()
        new = Doc.load(data, replica_id=old.replica_id)
        if new.save() != data:
            self._fail("snapshot", f"replica {who + 1}: save/load/save changed the bytes")
        if new.to_json() != old.to_json():
            self._fail("snapshot", f"replica {who + 1}: content changed across save/load")
        new.on_update(self._sender(who))
        self.docs[who] = new
        self.result.reloads += 1

    # --------------------------------------------------------------- edits

    def _fail(self, check: str, detail: str) -> None:
        self.result.failures.append(Failure(check, detail, self.step))

    def _edit(self, who: int) -> None:
        rng = self.rng
        roll = rng.random()
        self.result.edits += 1
        if roll < 0.50:
            self._edit_sequence(who, "text")
        elif roll < 0.62:
            self._edit_sequence(who, "list")
        elif roll < 0.74:
            self._edit_counter(who)
        elif roll < 0.87:
            self._edit_set(who)
        else:
            self._edit_map(who)

    def _edit_sequence(self, who: int, name: str) -> None:
        rng = self.rng
        doc = self.docs[who]
        seq = doc.get_text(name) if name == "text" else doc.get_array(name)
        before = seq.to_json()
        size = len(before)
        roll = rng.random()
        if roll < 0.22 and size:
            index = rng.randrange(size)
            count = min(size - index, rng.randint(1, 3))
            doomed = seq.ids()[index : index + count]
            seq.delete(index, count)
            self.deleted[name].update(doomed)
            expect = before[:index] + before[index + count :]
        else:
            # Typing styles: carry on at the cursor (forward run), keep
            # inserting at one spot (backward run), or jump somewhere else.
            if roll < 0.45:
                self.cursor[who] = rng.choice([0, size, rng.randint(0, size)])
            index = min(self.cursor[who], size)
            count = rng.randint(1, 4)
            if name == "text":
                new = "".join(rng.choice(ALPHABET) for _ in range(count))
                payload = list(new)
            else:
                payload = [rng.choice([rng.randint(-5, 5), "x", None, 1.5]) for _ in range(count)]
                new = payload
            order = seq.ids(include_deleted=True)
            visible = seq.ids()
            left, right = origins_for_insert(order, visible, index)
            first = len(doc._own)
            seq.insert(index, new)
            for k in range(count):
                eid = (doc.replica_id, first + k)
                self.origins[name][eid] = (left, right)
                self.values[name][eid] = payload[k]
                left = eid
            if rng.random() < 0.5:
                self.cursor[who] = index + count  # next burst continues forward
            expect = before[:index] + new + before[index:]
        if seq.to_json() != expect:
            self._fail("local-intent", f"replica {who + 1} {name}: got {seq.to_json()!r}")

    def _edit_counter(self, who: int) -> None:
        rng = self.rng
        doc = self.docs[who]
        delta = rng.randint(-3, 5)
        nested = doc.get_map("map").get("hits")
        if isinstance(nested, Counter) and rng.random() < 0.5:
            counter = nested
            self.nested_totals[counter.cid] = self.nested_totals.get(counter.cid, 0) + delta
        else:
            counter = doc.get_counter("counter")
            self.counter_total += delta
        before = counter.value
        counter.increment(delta)
        if counter.value != before + delta:
            self._fail("local-intent", f"replica {who + 1} counter did not move by {delta}")

    def _edit_set(self, who: int) -> None:
        rng = self.rng
        doc = self.docs[who]
        target = doc.get_orset("set")
        elem = rng.choice(ELEMENTS)
        if rng.random() < 0.6:
            tag = (doc.replica_id, len(doc._own))
            target.add(elem)
            self.set_adds[tag] = elem
            if elem not in target:
                self._fail("local-intent", f"replica {who + 1}: {elem!r} missing after add")
        else:
            self.set_removed.update(target.tags(elem))
            target.remove(elem)
            if elem in target:
                self._fail("local-intent", f"replica {who + 1}: {elem!r} present after remove")

    def _edit_map(self, who: int) -> None:
        rng = self.rng
        doc = self.docs[who]
        target = doc.get_map("map")
        key = rng.choice(KEYS)
        roll = rng.random()
        if key == "hits" and roll < 0.7:
            target.set_counter(key)
            value = ("counter", (doc.replica_id, len(doc._own) - 1))
            if not isinstance(target.get(key), Counter):
                self._fail("local-intent", f"replica {who + 1}: nested counter not visible")
        elif roll < 0.2:
            if key not in target:
                return
            target.delete(key)
            value = DELETED
            if key in target:
                self._fail("local-intent", f"replica {who + 1}: key {key!r} survived delete")
        else:
            value = rng.choice(["draft", "final", 7, None, False, 2.5])
            target.set(key, value)
            if target.get(key, DELETED) != value:
                self._fail("local-intent", f"replica {who + 1}: read back a different value")
        self.map_writes.setdefault(key, []).append((doc.lamport, doc.replica_id, value))

    # -------------------------------------------------------------- checks

    def _audit(self) -> None:
        """Mid-run: equal knowledge must mean equal state; sample list orders."""
        groups: dict = {}
        for i, doc in enumerate(self.docs):
            key = (
                tuple(sorted(doc.state_vector().items())),
                tuple((r, tuple(v)) for r, v in sorted(doc.delete_set().items())),
            )
            groups.setdefault(key, []).append(i)
        for members in groups.values():
            first = self.docs[members[0]]
            for other in members[1:]:
                if self.docs[other].to_json() != first.to_json():
                    self._fail(
                        "consistency",
                        f"replicas {members[0] + 1} and {other + 1} applied the same "
                        "operations but show different content",
                    )
        who = self.rng.randrange(len(self.docs))
        self._check_lists(who, sample=True)
        try:
            self.docs[who].check()
        except AssertionError as exc:
            self._fail("invariant", f"replica {who + 1}: {exc}")

    def _check_lists(self, who: int, sample: bool = False) -> None:
        doc = self.docs[who]
        for name in ("text", "list"):
            seq = doc.get_text(name) if name == "text" else doc.get_array(name)
            order = seq.ids(include_deleted=True)
            if sample:
                self.order_samples[name].append(order)
            for violation in check_maximal_non_interleaving(order, self.origins[name]):
                self._fail(
                    f"interleaving-{violation.rule}", f"replica {who + 1} {name}: {violation}"
                )

    def _final_checks(self) -> None:
        docs = self.docs
        reference = docs[0]
        ref_json = reference.to_json()
        ref_bytes = reference.save()
        for i, doc in enumerate(docs):
            if doc.pending():
                self._fail("stuck", f"replica {i + 1} still has {doc.pending()} buffered records")
            if i and (doc.to_json() != ref_json or doc.save() != ref_bytes):
                self._fail("divergence", f"replica {i + 1} differs from replica 1 after full sync")
            try:
                doc.check()
            except AssertionError as exc:
                self._fail("invariant", f"replica {i + 1}: {exc}")
            self._check_lists(i)
            self._check_content(i)
        fresh = Doc(999)
        fresh.apply_update(reference.encode_update())
        if fresh.to_json() != ref_json or fresh.save() != ref_bytes:
            self._fail("full-update", "a new replica built from one full update differs")
        if Doc.load(ref_bytes).save() != ref_bytes:
            self._fail("snapshot", "final snapshot does not round-trip")

    def _check_content(self, who: int) -> None:
        doc = self.docs[who]
        for name in ("text", "list"):
            seq = doc.get_text(name) if name == "text" else doc.get_array(name)
            order = seq.ids(include_deleted=True)
            typed = self.values[name]
            if sorted(order) != sorted(typed):
                self._fail("lost-or-duplicated", f"replica {who + 1} {name}: element IDs differ")
                continue
            want = [eid for eid in order if eid not in self.deleted[name]]
            if seq.ids() != want:
                self._fail("deletion", f"replica {who + 1} {name}: wrong set of visible elements")
            elif list(seq.to_json()) != [typed[eid] for eid in want]:
                self._fail(
                    "content", f"replica {who + 1} {name}: values do not match what was typed"
                )
            for sample in self.order_samples[name]:
                if not is_subsequence(sample, order):
                    self._fail(
                        "order-changed", f"replica {who + 1} {name}: elements swapped places"
                    )
                    break
        if doc.get_counter("counter").value != self.counter_total:
            self._fail(
                "counter",
                f"replica {who + 1}: counter is {doc.get_counter('counter').value}, "
                f"increments add up to {self.counter_total}",
            )
        for cid, total in self.nested_totals.items():
            nested = doc._containers.get(cid)
            if nested is None or nested.value != total:
                self._fail("counter", f"replica {who + 1}: nested counter {cid} is wrong")
        orset = doc.get_orset("set")
        for elem in ELEMENTS:
            live = sorted(
                t for t, e in self.set_adds.items() if e is elem and t not in self.set_removed
            )
            if orset.tags(elem) != live:
                self._fail("set", f"replica {who + 1}: wrong additions alive for {elem!r}")
        target = doc.get_map("map")
        for key, writes in self.map_writes.items():
            winner = max(writes, key=lambda w: (w[0], w[1]))[2]
            got = target.get(key, DELETED)
            if isinstance(winner, tuple):
                ok = isinstance(got, Counter) and got.cid == winner[1]
            else:
                ok = type(got) is type(winner) and got == winner
            if not ok:
                self._fail("map", f"replica {who + 1}: key {key!r} did not go to the last writer")

    # ----------------------------------------------------------------- run

    def run(self) -> SimResult:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001 - any crash is a finding, not a tool error
            self._fail("crash", f"{type(exc).__name__}: {exc}")
        return self.result

    def _run(self) -> None:
        cfg = self.cfg
        rng = self.rng
        n = cfg.replicas
        for step in range(1, cfg.steps + 1):
            self.step = step
            roll = rng.random()
            if roll < cfg.partition:
                self.island = [rng.randrange(2) for _ in range(n)]
                self.result.partitions += 1
            elif roll < cfg.partition + cfg.heal:
                self.island = [0] * n
            elif roll < cfg.partition + cfg.heal + cfg.sync:
                a, b = rng.sample(range(n), 2)
                if self.island[a] == self.island[b]:
                    self._pair_sync(a, b)
            elif roll < cfg.partition + cfg.heal + cfg.sync + cfg.reload:
                self._reload(rng.randrange(n))
            else:
                self._edit(rng.randrange(n))
            self._deliver()
            if step % cfg.audit_every == 0:
                self._audit()
            if len(self.result.failures) > 20:
                return
        # The story is over: heal the network and let everyone catch up.
        self.step = cfg.steps + 1
        self.island = [0] * n
        self._deliver(everything=True)
        if cfg.reliable:
            first = self.docs[0].to_json()
            for i, doc in enumerate(self.docs[1:], start=2):
                if doc.pending() or doc.to_json() != first:
                    self._fail(
                        "live-updates",
                        f"no message was lost, yet replica {i} differs from replica 1 "
                        "before any repair sync",
                    )
        for _ in range(2):
            for a in range(n):
                for b in range(n):
                    if a != b:
                        self.docs[b].apply_update(
                            self.docs[a].encode_update(self.docs[b].encode_state_vector())
                        )
        self._final_checks()


def run_seed(seed: int, config: SimConfig | None = None) -> SimResult:
    return Simulation(seed, config).run()


def run_many(seeds: int, config: SimConfig | None = None, first_seed: int = 0, stop_on_fail=False):
    """Run seeds ``first_seed .. first_seed+seeds-1``; return (results, totals)."""
    totals = {
        "seeds": 0,
        "failed": 0,
        "edits": 0,
        "sent": 0,
        "delivered": 0,
        "dropped": 0,
        "duplicated": 0,
        "partitions": 0,
        "syncs": 0,
        "reloads": 0,
    }
    failed: list[SimResult] = []
    for seed in range(first_seed, first_seed + seeds):
        result = run_seed(seed, config)
        totals["seeds"] += 1
        for key in ("edits", "sent", "delivered", "dropped", "duplicated"):
            totals[key] += getattr(result, key)
        for key in ("partitions", "syncs", "reloads"):
            totals[key] += getattr(result, key)
        if not result.ok:
            totals["failed"] += 1
            failed.append(result)
            if stop_on_fail:
                break
    return failed, totals
