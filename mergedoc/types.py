"""The shared data types a document is built from.

* :class:`Text` and :class:`Array` are sequences (FugueMax, see sequence.py).
* :class:`Map` is a last-writer-wins map: for every key the write with the
  highest (Lamport clock, replica ID) wins.
* :class:`ORSet` is an observed-remove ("add wins") set: removing an element
  removes exactly the additions the remover had seen, so an addition it had
  not seen survives.
* :class:`Counter` adds up increments; because every increment is applied
  exactly once on every replica, the plain sum is the same everywhere.

Every change to any of them is an *item* with a unique ID ``(replica,
sequence number)`` stored in the document's log. That single rule is what
makes state vectors and delta sync work the same way for all five types.
"""

from __future__ import annotations

import math

from .codec import check_scalar
from .sequence import DELETED, Node, Sequence

K_TEXT = 0
K_ARRAY = 1
K_MAP = 2
K_SET = 3
K_COUNTER = 4
KIND_NAMES = {K_TEXT: "text", K_ARRAY: "array", K_MAP: "map", K_SET: "set", K_COUNTER: "counter"}


class MapEntry:
    """One ``map[key] = value`` write."""

    __slots__ = ("rid", "seq", "container", "key", "value", "lamport")

    def __init__(self, rid, seq, container, key, value, lamport):
        self.rid = rid
        self.seq = seq
        self.container = container
        self.key = key
        self.value = value  # scalar, a Container, or DELETED
        self.lamport = lamport


class SetAdd:
    """One ``set.add(element)``; its ID is the "tag" a removal refers to."""

    __slots__ = ("rid", "seq", "container", "elem", "deleted")

    def __init__(self, rid, seq, container, elem):
        self.rid = rid
        self.seq = seq
        self.container = container
        self.elem = elem
        self.deleted = False


class Inc:
    """One counter increment (or decrement, when ``delta`` is negative)."""

    __slots__ = ("rid", "seq", "container", "delta")

    def __init__(self, rid, seq, container, delta):
        self.rid = rid
        self.seq = seq
        self.container = container
        self.delta = delta


class Container:
    """Base class: something that lives in a document and holds items."""

    kind = -1
    __slots__ = ("doc", "cid", "count")

    def __init__(self, doc, cid) -> None:
        self.doc = doc
        self.cid = cid  # (name, kind) for named roots, (rid, seq) for nested ones
        self.count = 0  # items ever integrated into this container

    def to_json(self):  # pragma: no cover - overridden
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.to_json()!r}>"


class _SequenceContainer(Container):
    __slots__ = ("_seq",)

    def __init__(self, doc, cid) -> None:
        super().__init__(doc, cid)
        self._seq = Sequence(self)

    def __len__(self) -> int:
        return self._seq.length

    def _insert(self, index: int, values) -> None:
        seq = self._seq
        if type(index) is not int:
            raise TypeError("index must be an integer")
        if not 0 <= index <= seq.length:
            raise IndexError(f"insert index {index} is outside 0..{seq.length}")
        if not values:
            return
        doc = self.doc
        log = doc._own
        start = len(log)
        log.extend(seq.insert_local(index, values, doc.replica_id, start))
        self.count += len(values)
        if doc._depth or doc._listeners:
            doc._local_done(start, None)

    def delete(self, index: int, length: int = 1) -> None:
        """Delete ``length`` elements starting at ``index``."""
        seq = self._seq
        if type(index) is not int or type(length) is not int:
            raise TypeError("index and length must be integers")
        if length < 0:
            raise ValueError("length must not be negative")
        if index < 0 or index + length > seq.length:
            raise IndexError(f"delete range {index}..{index + length} is outside 0..{seq.length}")
        if not length:
            return
        doc = self.doc
        nodes = seq.delete_local(index, length)
        if doc._depth or doc._listeners:
            doc._local_done(len(doc._own), nodes)

    def ids(self, include_deleted: bool = False) -> list[tuple[int, int]]:
        """Element IDs in document order (used by the checkers and tests)."""
        return [
            (n.rid, n.seq)
            for n in self._seq.iter_nodes()
            if include_deleted or n.value is not DELETED
        ]


class Text(_SequenceContainer):
    """Collaborative plain text. Indexes count Unicode code points."""

    kind = K_TEXT
    __slots__ = ()

    def insert(self, index: int, text: str) -> None:
        if not isinstance(text, str):
            raise TypeError("text must be a str")
        self._insert(index, text)

    def append(self, text: str) -> None:
        self.insert(self._seq.length, text)

    def to_string(self) -> str:
        return "".join(self._seq.values())

    __str__ = to_string
    to_json = to_string


class Array(_SequenceContainer):
    """Collaborative list of scalar values."""

    kind = K_ARRAY
    __slots__ = ()

    def insert(self, index: int, values) -> None:
        values = list(values)
        for value in values:
            check_scalar(value)
        self._insert(index, values)

    def append(self, value) -> None:
        self.insert(self._seq.length, [value])

    def __getitem__(self, index: int):
        seq = self._seq
        if type(index) is not int:
            raise TypeError("index must be an integer")
        if index < 0:
            index += seq.length
        if not 0 <= index < seq.length:
            raise IndexError("array index out of range")
        return seq.node_at(index).value

    def to_list(self) -> list:
        return self._seq.values()

    to_json = to_list


class Map(Container):
    """Last-writer-wins map from string keys to scalars or nested containers."""

    kind = K_MAP
    __slots__ = ("_entries",)

    def __init__(self, doc, cid) -> None:
        super().__init__(doc, cid)
        self._entries: dict[str, MapEntry] = {}  # the winning write per key

    # ---- writes

    def set(self, key: str, value) -> None:
        check_scalar(value)
        self._write(key, value)

    def delete(self, key: str) -> None:
        """Remove ``key``. A concurrent ``set`` with a higher clock still wins."""
        if key in self:
            self._write(key, DELETED)

    def set_text(self, key: str) -> Text:
        return self._write(key, None, K_TEXT)

    def set_array(self, key: str) -> Array:
        return self._write(key, None, K_ARRAY)

    def set_map(self, key: str) -> Map:
        return self._write(key, None, K_MAP)

    def set_orset(self, key: str) -> ORSet:
        return self._write(key, None, K_SET)

    def set_counter(self, key: str) -> Counter:
        return self._write(key, None, K_COUNTER)

    def _write(self, key, value, kind=None):
        if not isinstance(key, str):
            raise TypeError("map keys must be strings")
        doc = self.doc
        log = doc._own
        start = len(log)
        if kind is not None:
            value = CONTAINER_TYPES[kind](doc, (doc.replica_id, start))
            doc._containers[value.cid] = value
        doc.lamport += 1
        entry = MapEntry(doc.replica_id, start, self, key, value, doc.lamport)
        log.append(entry)
        self._integrate(entry)
        if doc._depth or doc._listeners:
            doc._local_done(start, None)
        return value if isinstance(value, Container) else None

    # ---- merge

    def _integrate(self, entry: MapEntry) -> None:
        self.count += 1
        current = self._entries.get(entry.key)
        if current is None or self._wins(entry, current):
            self._entries[entry.key] = entry

    def _wins(self, new: MapEntry, old: MapEntry) -> bool:
        """LWW rule: higher Lamport clock wins, replica ID breaks ties."""
        return (new.lamport, new.rid) > (old.lamport, old.rid)

    # ---- reads

    def get(self, key: str, default=None):
        entry = self._entries.get(key)
        if entry is None or entry.value is DELETED:
            return default
        return entry.value

    def __getitem__(self, key: str):
        entry = self._entries.get(key)
        if entry is None or entry.value is DELETED:
            raise KeyError(key)
        return entry.value

    def __contains__(self, key) -> bool:
        entry = self._entries.get(key)
        return entry is not None and entry.value is not DELETED

    def keys(self) -> list[str]:
        return sorted(k for k, e in self._entries.items() if e.value is not DELETED)

    def __len__(self) -> int:
        return len(self.keys())

    def to_json(self) -> dict:
        out = {}
        for key in self.keys():
            value = self._entries[key].value
            out[key] = value.to_json() if isinstance(value, Container) else value
        return out


def _elem_key(elem):
    """Dictionary key for a set element: keeps 1, 1.0 and True distinct."""
    return (type(elem).__name__, elem)


class ORSet(Container):
    """Observed-remove set of scalars. A concurrent add beats a remove."""

    kind = K_SET
    __slots__ = ("_adds",)

    def __init__(self, doc, cid) -> None:
        super().__init__(doc, cid)
        self._adds: dict[tuple, list[SetAdd]] = {}  # live additions per element

    def add(self, elem) -> None:
        check_scalar(elem)
        if isinstance(elem, float) and math.isnan(elem):
            raise ValueError("NaN cannot be a set element (it is not equal to itself)")
        if isinstance(elem, bytearray):
            elem = bytes(elem)
        doc = self.doc
        log = doc._own
        start = len(log)
        item = SetAdd(doc.replica_id, start, self, elem)
        log.append(item)
        self._integrate(item)
        if doc._depth or doc._listeners:
            doc._local_done(start, None)

    def remove(self, elem) -> bool:
        """Remove every addition of ``elem`` this replica has seen."""
        try:
            items = self._adds.get(_elem_key(elem))
        except TypeError:
            return False
        if not items:
            return False
        items = list(items)
        for item in items:
            self._remove(item)
        doc = self.doc
        if doc._depth or doc._listeners:
            doc._local_done(len(doc._own), items)
        return True

    def _integrate(self, item: SetAdd) -> None:
        self.count += 1
        if not item.deleted:
            self._adds.setdefault(_elem_key(item.elem), []).append(item)

    def _remove(self, item: SetAdd) -> bool:
        if item.deleted:
            return False
        item.deleted = True
        key = _elem_key(item.elem)
        live = self._adds[key]
        live.remove(item)
        if not live:
            del self._adds[key]
        return True

    def __contains__(self, elem) -> bool:
        try:
            return _elem_key(elem) in self._adds
        except TypeError:
            return False

    def __len__(self) -> int:
        return len(self._adds)

    def values(self) -> list:
        """Elements in a fixed order (by type name, then value)."""
        return [key[1] for key in sorted(self._adds)]

    def tags(self, elem) -> list[tuple[int, int]]:
        """IDs of the live additions of ``elem`` (used by the checkers)."""
        return sorted((i.rid, i.seq) for i in self._adds.get(_elem_key(elem), ()))

    to_json = values


class Counter(Container):
    """A counter that can go up and down."""

    kind = K_COUNTER
    __slots__ = ("value",)

    def __init__(self, doc, cid) -> None:
        super().__init__(doc, cid)
        self.value = 0

    def increment(self, delta: int = 1) -> None:
        if type(delta) is not int:
            raise TypeError("delta must be an integer")
        check_scalar(delta)
        doc = self.doc
        log = doc._own
        start = len(log)
        item = Inc(doc.replica_id, start, self, delta)
        log.append(item)
        self._integrate(item)
        if doc._depth or doc._listeners:
            doc._local_done(start, None)

    def decrement(self, delta: int = 1) -> None:
        self.increment(-delta)

    def _integrate(self, item: Inc) -> None:
        self.count += 1
        self.value += item.delta

    def to_json(self) -> int:
        return self.value


CONTAINER_TYPES = {K_TEXT: Text, K_ARRAY: Array, K_MAP: Map, K_SET: ORSet, K_COUNTER: Counter}

__all__ = [
    "Array",
    "Container",
    "Counter",
    "Inc",
    "Map",
    "MapEntry",
    "Node",
    "ORSet",
    "SetAdd",
    "Text",
]
