"""The document: one replica's copy of the shared state.

A :class:`Doc` owns

* a **log**: for every replica, the list of items that replica created, in
  order. ``log[r][n]`` is the item with ID ``(r, n)``, so the log doubles as
  the ID index;
* the **containers** (texts, maps, sets, counters) those items belong to;
* a **pending buffer** for items that arrived before something they depend
  on (their parent character, the container they live in, or simply the
  previous item from the same replica).

The *state vector* is just ``{replica: len(log[replica])}``. Two replicas
sync by swapping state vectors and sending each other the items the other
one lacks, plus their delete sets. Applying the same update twice does
nothing, and updates can arrive in any order.
"""

from __future__ import annotations

import contextlib
import os
import secrets

from . import encoding
from .codec import DecodeError
from .encoding import (
    R_ARRAY,
    R_INC,
    R_MAPSET,
    R_SETADD,
    R_TEXT,
    Rec,
    decode_snapshot,
    decode_state_vector,
    decode_update,
    encode_snapshot,
    encode_state_vector,
    ranges_of,
)
from .sequence import DELETED, Node
from .types import (
    CONTAINER_TYPES,
    K_ARRAY,
    K_COUNTER,
    K_MAP,
    K_SET,
    K_TEXT,
    KIND_NAMES,
    Array,
    Counter,
    Inc,
    Map,
    MapEntry,
    ORSet,
    SetAdd,
    Text,
)

MAX_REPLICA_ID = (1 << 63) - 1
MAX_PENDING = 1_000_000  # buffered out-of-order records before we give up
MAX_FILE_BYTES = 1 << 30  # refuse to read snapshot files larger than 1 GiB


class UpdateError(ValueError):
    """An update decoded fine but asks for something impossible."""


class Doc:
    """One replica of a collaborative document."""

    def __init__(self, replica_id: int | None = None) -> None:
        if replica_id is None:
            replica_id = secrets.randbits(48)
        if type(replica_id) is not int or not 0 <= replica_id <= MAX_REPLICA_ID:
            raise ValueError("replica_id must be an integer between 0 and 2**63-1")
        self.replica_id = replica_id
        self.lamport = 0  # highest map-write clock seen so far
        self._log: dict[int, list] = {replica_id: []}
        self._own = self._log[replica_id]
        self._containers: dict[tuple, object] = {}
        self._pending: dict[int, dict[int, Rec]] = {}
        self._pending_count = 0
        self._pending_del: dict[int, set[tuple[int, int]]] = {}
        self._listeners: list = []
        self._depth = 0
        self._txn_start: int | None = None
        self._txn_dels: list = []

    # ------------------------------------------------------------- root types

    def get_text(self, name: str = "text") -> Text:
        """The shared text called ``name`` (created on first use)."""
        return self._named(name, K_TEXT)

    def get_array(self, name: str = "array") -> Array:
        return self._named(name, K_ARRAY)

    def get_map(self, name: str = "map") -> Map:
        return self._named(name, K_MAP)

    def get_orset(self, name: str = "set") -> ORSet:
        return self._named(name, K_SET)

    def get_counter(self, name: str = "counter") -> Counter:
        return self._named(name, K_COUNTER)

    def _named(self, name: str, kind: int):
        if not isinstance(name, str):
            raise TypeError("container names must be strings")
        cid = (name, kind)
        container = self._containers.get(cid)
        if container is None:
            container = self._containers[cid] = CONTAINER_TYPES[kind](self, cid)
        return container

    def _create_nested(self, cid: tuple[int, int], kind: int):
        container = self._containers[cid] = CONTAINER_TYPES[kind](self, cid)
        return container

    def to_json(self) -> dict:
        """Plain Python view of every named root that has ever been written.

        If two roots of different types share a name, the one with the lower
        type code keeps the plain name and the others get ``name#type``.
        """
        out = {}
        named = [c for c in self._containers.values() if type(c.cid[0]) is str and c.count]
        for container in sorted(named, key=lambda c: c.cid):
            name = container.cid[0]
            if name in out:
                name = f"{name}#{KIND_NAMES[container.kind]}"
            out[name] = container.to_json()
        return out

    # ----------------------------------------------------------- local edits

    @contextlib.contextmanager
    def transact(self):
        """Group several local edits into one outgoing update.

        There is no rollback: if the block raises, the edits made so far
        stay applied and are still sent.
        """
        self._depth += 1
        try:
            yield self
        finally:
            self._depth -= 1
            if not self._depth:
                self._flush()

    def on_update(self, callback) -> None:
        """Call ``callback(update_bytes)`` after every local edit/transaction."""
        self._listeners.append(callback)

    def _local_done(self, start: int, deleted) -> None:
        if self._txn_start is None:
            self._txn_start = start
        if deleted:
            self._txn_dels.extend(deleted)
        if not self._depth:
            self._flush()

    def _flush(self) -> None:
        start = self._txn_start
        dels = self._txn_dels
        if start is None:
            return
        self._txn_start = None
        self._txn_dels = []
        if not self._listeners:
            return
        ranges = ranges_of((d.rid, d.seq) for d in dels) if dels else {}
        data = encoding.encode_update(self, {self.replica_id: start}, ranges)
        for callback in list(self._listeners):
            callback(data)

    # ------------------------------------------------------------------ sync

    def state_vector(self) -> dict[int, int]:
        """``{replica: number of items we hold from it}``."""
        return {rid: len(items) for rid, items in self._log.items() if items}

    def encode_state_vector(self) -> bytes:
        return encode_state_vector(self.state_vector())

    def delete_set(self) -> dict[int, list[tuple[int, int]]]:
        """Every deleted item ID, as sorted ``(start, end)`` ranges per replica."""
        out = {}
        for rid, items in self._log.items():
            ranges = []
            start = -1
            for seq, item in enumerate(items):
                kind = type(item)
                gone = (kind is Node and item.value is DELETED) or (kind is SetAdd and item.deleted)
                if gone:
                    if start < 0:
                        start = seq
                elif start >= 0:
                    ranges.append((start, seq))
                    start = -1
            if start >= 0:
                ranges.append((start, len(items)))
            if ranges:
                out[rid] = ranges
        return out

    def encode_update(self, since: dict[int, int] | bytes | None = None) -> bytes:
        """Everything a peer with state vector ``since`` is missing.

        With no argument this is the whole document. The full delete set is
        always included, because deletions are not numbered and so cannot be
        diffed by state vector; applying them again is harmless.
        """
        if since is None:
            since = {}
        elif not isinstance(since, dict):
            since = decode_state_vector(since)
        starts = {rid: since.get(rid, 0) for rid in self._log}
        return encoding.encode_update(self, starts, self.delete_set())

    def apply_update(self, data: bytes) -> None:
        """Merge an update from another replica. Safe to call repeatedly."""
        recs, dels = decode_update(data)
        for rec in recs:
            self._offer(rec)
        if self._pending:
            self._drain()
        for rid, start, end in dels:
            self._delete_range(rid, start, end)

    def pending(self) -> int:
        """How many received records are waiting for something they need."""
        return self._pending_count

    # ------------------------------------------------------------ persistence

    def save(self) -> bytes:
        """Snapshot of the whole document (see encoding.py for the format)."""
        return encode_snapshot(self)

    @classmethod
    def load(cls, data: bytes, replica_id: int | None = None) -> Doc:
        """Rebuild a document from :meth:`save` output.

        The copy gets a fresh replica ID unless you pass one. Only reuse an
        ID if this snapshot contains *every* edit ever made under that ID;
        otherwise two different items would share an ID.
        """
        doc = cls(replica_id)
        try:
            decode_snapshot(doc, data)
        except (IndexError, KeyError) as exc:  # pragma: no cover - defensive
            raise DecodeError("snapshot is malformed") from exc
        doc._own = doc._log.setdefault(doc.replica_id, [])
        return doc

    def save_file(self, path: str) -> int:
        """Write a snapshot atomically (temp file, then rename). Returns bytes."""
        data = self.save()
        tmp = f"{path}.tmp-{os.getpid()}"
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        return len(data)

    @classmethod
    def load_file(cls, path: str, replica_id: int | None = None) -> Doc:
        if os.path.isdir(path):
            raise IsADirectoryError(f"{path} is a folder, not a snapshot file")
        if os.path.getsize(path) > MAX_FILE_BYTES:
            raise DecodeError("snapshot file is larger than 1 GiB")
        with open(path, "rb") as handle:
            return cls.load(handle.read(), replica_id)

    # ------------------------------------------------------- merge internals

    def _have(self, ref: tuple[int, int]) -> bool:
        items = self._log.get(ref[0])
        return items is not None and ref[1] < len(items)

    def _missing(self, rec: Rec) -> bool:
        """True if something ``rec`` refers to has not arrived yet."""
        if rec.parent is not None and not self._have(rec.parent):
            return True
        if rec.rorigin is not None and not self._have(rec.rorigin):
            return True
        cid = rec.cid
        return cid is not None and type(cid[0]) is not str and not self._have(cid)

    def _offer(self, rec: Rec) -> None:
        have = len(self._log.get(rec.rid, ()))
        if rec.seq + rec.length <= have:
            return  # duplicate: we already hold all of it
        if rec.seq < have:
            rec = rec.trim(have - rec.seq)
        if rec.seq > have or self._missing(rec):
            self._stash(rec)
            return
        self._integrate(rec)

    def _stash(self, rec: Rec) -> None:
        bucket = self._pending.setdefault(rec.rid, {})
        old = bucket.get(rec.seq)
        if old is not None:
            if old.length >= rec.length:
                return
        else:
            self._pending_count += 1
            if self._pending_count > MAX_PENDING:
                raise UpdateError("too many out-of-order records are buffered")
        bucket[rec.seq] = rec

    def _next_pending(self, rid: int) -> Rec | None:
        bucket = self._pending[rid]
        have = len(self._log.get(rid, ()))
        rec = bucket.get(have)
        if rec is not None:
            return rec
        found = None
        for start in list(bucket):
            if start >= have:
                continue
            rec = bucket.pop(start)
            self._pending_count -= 1
            if start + rec.length > have and found is None:
                found = rec.trim(have - start)
        if found is not None:
            bucket[have] = found
            self._pending_count += 1
        return found

    def _drain(self) -> None:
        """Keep integrating buffered records until nothing more fits."""
        progress = True
        while progress and self._pending:
            progress = False
            for rid in list(self._pending):
                bucket = self._pending[rid]
                while bucket:
                    rec = self._next_pending(rid)
                    if rec is None or self._missing(rec):
                        break
                    del bucket[rec.seq]
                    self._pending_count -= 1
                    self._integrate(rec)
                    progress = True
                if not bucket:
                    del self._pending[rid]

    def _node(self, ref: tuple[int, int]) -> Node:
        item = self._log[ref[0]][ref[1]]
        if type(item) is not Node:
            raise UpdateError("a sequence element refers to something that is not an element")
        return item

    def _target(self, cid, kind: int):
        if type(cid[0]) is str:
            if cid[1] != kind:
                raise UpdateError("an item was sent to a container of the wrong type")
            return self._named(cid[0], kind)
        container = self._containers.get(cid)
        if container is None or container.kind != kind:
            raise UpdateError("an item was sent to a container of the wrong type")
        return container

    def _integrate(self, rec: Rec) -> None:
        """Apply one record whose dependencies are all present."""
        kind = rec.kind
        rid = rec.rid
        first = rec.seq
        if kind <= R_ARRAY:
            want = K_TEXT if kind == R_TEXT else K_ARRAY
            if rec.parent is None:
                container = self._target(rec.cid, want)
                seq = container._seq
                parent = seq.root
            else:
                parent = self._node(rec.parent)
                seq = parent.block.owner
                container = seq.container
                if container.kind != want:
                    raise UpdateError("an item was sent to a container of the wrong type")
            rorigin = None
            if rec.rorigin is not None:
                rorigin = self._node(rec.rorigin)
                if rorigin.block.owner is not seq:
                    raise UpdateError("right origin is in a different sequence")
            content = rec.content
            if rec.right:
                head = Node(rid, first, DELETED, parent, True, rorigin)
                follow = rorigin
            else:
                head = Node(rid, first, DELETED, parent, False, None)
                follow = parent
            nodes = [head]
            prev = head
            for k in range(1, rec.length):
                prev = Node(rid, first + k, DELETED, prev, True, follow)
                nodes.append(prev)
            if content is not None:
                for node, value in zip(nodes, content, strict=True):
                    node.value = value
            seq.integrate(nodes)
            self._log.setdefault(rid, []).extend(nodes)
            container.count += rec.length
        elif kind == R_MAPSET:
            container = self._target(rec.cid, K_MAP)
            value = rec.value
            if type(value) is tuple:
                value = self._create_nested((rid, first), value[1])
            item = MapEntry(rid, first, container, rec.key, value, rec.lamport)
            self._log.setdefault(rid, []).append(item)
            container._integrate(item)
            if rec.lamport > self.lamport:
                self.lamport = rec.lamport
        elif kind == R_SETADD:
            container = self._target(rec.cid, K_SET)
            item = SetAdd(rid, first, container, rec.value)
            self._log.setdefault(rid, []).append(item)
            container._integrate(item)
        elif kind == R_INC:
            container = self._target(rec.cid, K_COUNTER)
            item = Inc(rid, first, container, rec.value)
            self._log.setdefault(rid, []).append(item)
            container._integrate(item)
        else:  # pragma: no cover - the decoder never produces other kinds
            raise UpdateError("unknown record kind")
        if self._pending_del:
            waiting = self._pending_del.pop(rid, None)
            if waiting:
                for start, end in waiting:
                    self._delete_range(rid, start, end)

    def _delete_range(self, rid: int, start: int, end: int) -> None:
        items = self._log.get(rid, ())
        have = len(items)
        for seq in range(start, min(end, have)):
            self._delete_item(items[seq])
        if end > have:
            self._buffer_delete(rid, max(start, have), end)

    def _buffer_delete(self, rid: int, start: int, end: int) -> None:
        """Remember a deletion whose target has not arrived yet."""
        self._pending_del.setdefault(rid, set()).add((start, end))

    def _delete_item(self, item) -> None:
        kind = type(item)
        if kind is Node:
            item.block.owner.delete_remote(item)
        elif kind is SetAdd:
            item.container._remove(item)
        else:
            raise UpdateError("a deletion targets an item that cannot be deleted")

    # ------------------------------------------------------------ diagnostics

    def check(self) -> None:
        """Raise AssertionError if any internal invariant is broken."""
        for rid, items in self._log.items():
            for seq, item in enumerate(items):
                if item.rid != rid or item.seq != seq:
                    raise AssertionError("log slot does not match the item's ID")
        for container in self._containers.values():
            if container.kind <= K_ARRAY:
                container._seq.check()
                if container.count != container._seq.total:
                    raise AssertionError("sequence item count is wrong")
            elif container.kind == K_MAP:
                for key, entry in container._entries.items():
                    if entry.key != key or entry.container is not container:
                        raise AssertionError("map entry is filed under the wrong key")
            elif container.kind == K_SET:
                for items in container._adds.values():
                    if not items or any(i.deleted for i in items):
                        raise AssertionError("set index holds a removed addition")

    def stats(self) -> dict:
        """Counts that describe the size of the internal state."""
        nodes = tombstones = blocks = 0
        for container in self._containers.values():
            if container.kind <= K_ARRAY:
                seq = container._seq
                nodes += seq.total
                tombstones += seq.total - seq.length
                blocks += len(seq.blocks)
        return {
            "replicas": len(self.state_vector()),
            "items": sum(len(items) for items in self._log.values()),
            "sequence_elements": nodes,
            "tombstones": tombstones,
            "blocks": blocks,
            "containers": len(self._containers),
            "pending": self._pending_count,
        }


__all__ = ["DecodeError", "Doc", "UpdateError"]
