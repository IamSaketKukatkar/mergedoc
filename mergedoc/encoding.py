"""Binary formats: updates (for the network) and snapshots (for disk).

Update format
-------------
An update is "some items plus some deletions". Items are grouped by the
replica that created them and listed in sequence-number order, so IDs are
never written out one by one: a section says "replica R, starting at 41" and
every record that follows just takes the next numbers.

Typing produces long chains (each character is the right child of the one
before), so a whole chain is one record: a tag byte, where the chain hangs,
and the characters as UTF-8. Deleted characters are sent as a bare count with
no text at all: the receiver is about to mark them deleted anyway.

Snapshot format
---------------
A snapshot stores each sequence in *document order*. Loading is then one
straight pass that appends nodes to blocks: no searching for positions, no
buffering of out-of-order items, and no text is kept for deleted characters.
A CRC-32 at the end catches truncated or corrupted files.
"""

from __future__ import annotations

import zlib

from .codec import V_CONTAINER, V_DELETED, DecodeError, Reader, Writer
from .sequence import DELETED, Node
from .types import (
    K_ARRAY,
    K_MAP,
    K_SET,
    K_TEXT,
    KIND_NAMES,
    Container,
    Inc,
    MapEntry,
    SetAdd,
)

MAGIC_UPDATE = b"MDu\x01"
MAGIC_SNAPSHOT = b"MDs\x01"
MAGIC_VECTOR = b"MDv\x01"

# Record kinds (low 3 bits of the tag byte in an update).
R_TEXT = 0
R_ARRAY = 1
R_MAPSET = 2
R_SETADD = 3
R_INC = 4
R_CONTAINER = 5

# Flags for sequence records (R_TEXT / R_ARRAY).
F_CONT = 0x08  # continues the previous record: right child of its last node
F_RIGHT = 0x10  # head is a right child (else a left child)
F_DEL = 0x20  # the run is deleted: a count follows instead of content
F_ROOT = 0x40  # head hangs off the start of the sequence
F_END = 0x80  # head's right origin is "end of list"

F_NAMED = 0x08  # R_CONTAINER: a named root follows (else a nested container ID)

MAX_RUN = 1 << 20  # longest run one record may describe
MAX_SNAPSHOT_ITEMS = 1 << 26  # refuse snapshots that claim more items than this


class Rec:
    """A decoded record that has not been merged into a document yet."""

    __slots__ = (
        "kind",
        "rid",
        "seq",
        "length",
        "cid",
        "parent",
        "right",
        "rorigin",
        "content",
        "key",
        "lamport",
        "value",
    )

    def __init__(self, kind, rid, seq, length, cid):
        self.kind = kind
        self.rid = rid
        self.seq = seq
        self.length = length
        self.cid = cid  # target container ID, or None when the parent implies it
        self.parent = None  # sequence records: (rid, seq) of the parent, None = start
        self.right = True
        self.rorigin = None  # (rid, seq) of the right origin, None = end / not used
        self.content = None  # str, list, or None for a deleted run
        self.key = None
        self.lamport = 0
        self.value = None  # scalar, ("container", kind), DELETED, or an int delta

    def trim(self, skip: int) -> Rec:
        """The same run without its first ``skip`` elements (already known)."""
        out = Rec(self.kind, self.rid, self.seq + skip, self.length - skip, None)
        out.parent = (self.rid, self.seq + skip - 1)
        out.right = True
        out.rorigin = self.rorigin if self.right else self.parent
        out.content = None if self.content is None else self.content[skip:]
        return out


# --------------------------------------------------------------------------
# State vectors
# --------------------------------------------------------------------------


def encode_state_vector(vector: dict[int, int]) -> bytes:
    w = Writer()
    w.raw(MAGIC_VECTOR)
    entries = sorted((rid, n) for rid, n in vector.items() if n > 0)
    w.uint(len(entries))
    for rid, n in entries:
        w.uint(rid)
        w.uint(n)
    return w.getvalue()


def decode_state_vector(data: bytes) -> dict[int, int]:
    r = _open(data, MAGIC_VECTOR, "state vector")
    out = {}
    for _ in range(r.count(2)):
        rid = r.uint()
        if rid in out:
            raise DecodeError("state vector lists a replica twice")
        out[rid] = r.uint()
    r.expect_end()
    return out


def _open(data: bytes, magic: bytes, what: str) -> Reader:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"{what} must be bytes")
    data = bytes(data)
    if data[:3] != magic[:3]:
        raise DecodeError(f"this is not a mergedoc {what}")
    if data[3:4] != magic[3:4]:
        raise DecodeError(f"unsupported {what} format version")
    return Reader(data, 4)


# --------------------------------------------------------------------------
# Updates: encode
# --------------------------------------------------------------------------


def ranges_of(ids) -> dict[int, list[tuple[int, int]]]:
    """Turn (rid, seq) pairs into sorted half-open ranges per replica."""
    out: dict[int, list[tuple[int, int]]] = {}
    for rid, seq in sorted(ids):
        ranges = out.setdefault(rid, [])
        if ranges and ranges[-1][1] == seq:
            ranges[-1] = (ranges[-1][0], seq + 1)
        elif not ranges or ranges[-1][1] < seq:
            ranges.append((seq, seq + 1))
    return out


def encode_update(doc, starts: dict[int, int], deletions: dict[int, list[tuple[int, int]]]):
    """Encode every item at or after ``starts[rid]`` plus ``deletions``."""
    table: dict[int, int] = {}

    def ref(rid: int) -> int:
        index = table.get(rid)
        if index is None:
            index = table[rid] = len(table)
        return index

    body = Writer()
    log = doc._log
    sections = [(rid, s) for rid, s in sorted(starts.items()) if s < len(log.get(rid, ()))]
    body.uint(len(sections))
    for rid, start in sections:
        body.uint(ref(rid))
        body.uint(start)
        records = Writer()
        count = _encode_section(records, log[rid], start, ref)
        body.uint(count)
        body.raw(records.buf)
    live = [(rid, ranges) for rid, ranges in sorted(deletions.items()) if ranges]
    body.uint(len(live))
    for rid, ranges in live:
        body.uint(ref(rid))
        body.uint(len(ranges))
        prev = 0
        for start, end in ranges:
            body.uint(start - prev)
            body.uint(end - start)
            prev = end
    out = Writer()
    out.raw(MAGIC_UPDATE)
    out.uint(len(table))
    for rid in table:
        out.uint(rid)
    out.raw(body.buf)
    return out.getvalue()


def _write_cid(w: Writer, cid, ref) -> None:
    if type(cid[0]) is str:
        w.byte(R_CONTAINER | F_NAMED)
        w.byte(cid[1])
        w.text(cid[0])
    else:
        w.byte(R_CONTAINER)
        w.uint(ref(cid[0]))
        w.uint(cid[1])


def _write_rel(w: Writer, rid: int, seq: int, target, ref) -> None:
    """Write a reference to ``target`` relative to the ID ``(rid, seq)``.

    Most references point at something the same replica wrote a moment ago,
    so "same replica, N items back" usually fits in one byte.
    """
    if target.rid == rid:
        delta = target.seq - seq
        w.uint(((delta << 1) if delta >= 0 else ((-delta << 1) - 1)) << 1)
    else:
        w.uint((ref(target.rid) << 1) | 1)
        w.uint(target.seq)


def _read_rel(r: Reader, table: list[int], rid: int, seq: int, past_only: bool = False):
    """Read a reference written by :func:`_write_rel`.

    With ``past_only`` a same-replica reference must point at an earlier
    item: an item can never depend on itself or on its own future.
    """
    head = r.uint()
    if head & 1:
        index = head >> 1
        if index >= len(table):
            raise DecodeError("reference to a replica that is not in the table")
        return (table[index], r.uint())
    head >>= 1
    target = seq + ((head >> 1) if not head & 1 else -((head + 1) >> 1))
    if target < 0:
        raise DecodeError("relative reference points before the first item")
    if past_only and target >= seq:
        raise DecodeError("an item refers to itself or to a later item of the same replica")
    return (rid, target)


def _write_value(w: Writer, value) -> None:
    if value is DELETED:
        w.byte(V_DELETED)
    elif isinstance(value, Container):
        w.byte(V_CONTAINER)
        w.byte(value.kind)
    else:
        w.scalar(value)


def _encode_section(w: Writer, items: list, start: int, ref) -> int:
    count = 0
    current = None  # container the decoder currently has selected
    prev = None  # last node of the previous sequence record
    follow = None  # right origin shared by the nodes that follow a head
    i = start
    n = len(items)
    while i < n:
        item = items[i]
        if type(item) is Node:
            seq = item.block.owner
            deleted = item.value is DELETED
            cont = (
                prev is not None
                and item.parent is prev
                and item.right_side
                and item.rorigin is follow
            )
            if not cont:
                follow = item.rorigin if item.right_side else item.parent
            last = item
            j = i + 1
            stop = min(n, i + MAX_RUN)
            while j < stop:
                nxt = items[j]
                if (
                    type(nxt) is not Node
                    or nxt.parent is not last
                    or not nxt.right_side
                    or nxt.rorigin is not follow
                    or (nxt.value is DELETED) is not deleted
                ):
                    break
                last = nxt
                j += 1
            container = seq.container
            tag = R_TEXT if container.kind == K_TEXT else R_ARRAY
            if deleted:
                tag |= F_DEL
            if cont:
                w.byte(tag | F_CONT)
            else:
                parent = item.parent
                if parent is seq.root:
                    tag |= F_ROOT
                    if current is not container:
                        _write_cid(w, container.cid, ref)
                        count += 1
                        current = container
                if item.right_side:
                    tag |= F_RIGHT
                    if item.rorigin is None:
                        tag |= F_END
                w.byte(tag)
                if parent is not seq.root:
                    _write_rel(w, item.rid, i, parent, ref)
                if item.right_side and item.rorigin is not None:
                    _write_rel(w, item.rid, i, item.rorigin, ref)
            if deleted:
                w.uint(j - i)
            elif container.kind == K_TEXT:
                w.text("".join([node.value for node in items[i:j]]))
            else:
                w.uint(j - i)
                for node in items[i:j]:
                    w.scalar(node.value)
            prev = last
            i = j
            count += 1
            continue
        prev = None
        container = item.container
        if current is not container:
            _write_cid(w, container.cid, ref)
            count += 1
            current = container
        kind = type(item)
        if kind is MapEntry:
            w.byte(R_MAPSET)
            w.text(item.key)
            w.uint(item.lamport)
            _write_value(w, item.value)
        elif kind is SetAdd:
            w.byte(R_SETADD)
            w.scalar(item.elem)
        else:
            w.byte(R_INC)
            w.sint(item.delta)
        count += 1
        i += 1
    return count


# --------------------------------------------------------------------------
# Updates: decode
# --------------------------------------------------------------------------


def _read_table(r: Reader) -> list[int]:
    table = [r.uint() for _ in range(r.count())]
    if len(set(table)) != len(table):
        raise DecodeError("replica table lists a replica twice")
    return table


def _read_ref(r: Reader, table: list[int]) -> tuple[int, int]:
    index = r.uint()
    if index >= len(table):
        raise DecodeError("reference to a replica that is not in the table")
    return (table[index], r.uint())


def _read_value(r: Reader):
    tag = r.byte()
    if tag == V_DELETED:
        return DELETED
    if tag == V_CONTAINER:
        kind = r.byte()
        if kind not in KIND_NAMES:
            raise DecodeError(f"unknown container kind {kind}")
        return ("container", kind)
    return r.scalar_after_tag(tag)


def decode_update(data: bytes) -> tuple[list[Rec], list[tuple[int, int, int]]]:
    """Parse an update into records and (rid, start, end) deletion ranges."""
    r = _open(data, MAGIC_UPDATE, "update")
    table = _read_table(r)
    recs: list[Rec] = []
    seen = set()
    for _ in range(r.count(3)):
        ref = _read_ref(r, table)
        rid, seq = ref
        if rid in seen:
            raise DecodeError("update has two sections for one replica")
        seen.add(rid)
        _decode_section(r, table, rid, seq, recs)
    dels = []
    for _ in range(r.count(2)):
        index = r.uint()
        if index >= len(table):
            raise DecodeError("deletion refers to a replica that is not in the table")
        rid = table[index]
        pos = 0
        for _ in range(r.count(2)):
            start = pos + r.uint()
            length = r.uint()
            if not length:
                raise DecodeError("empty deletion range")
            pos = start + length
            dels.append((rid, start, pos))
    r.expect_end()
    return recs, dels


def _decode_section(r: Reader, table, rid: int, seq: int, recs: list[Rec]) -> None:
    cid = None
    have_prev = False
    follow = None
    for _ in range(r.count()):
        tag = r.byte()
        kind = tag & 7
        if kind == R_CONTAINER:
            if tag & F_NAMED:
                if tag & ~(7 | F_NAMED):
                    raise DecodeError("bad flags on a container record")
                ckind = r.byte()
                if ckind not in KIND_NAMES:
                    raise DecodeError(f"unknown container kind {ckind}")
                cid = (r.text(), ckind)
            else:
                if tag & ~7:
                    raise DecodeError("bad flags on a container record")
                cid = _read_ref(r, table)
            continue
        if kind <= R_ARRAY:
            rec = Rec(kind, rid, seq, 0, None)
            if tag & F_CONT:
                if not have_prev or tag & (F_RIGHT | F_ROOT | F_END):
                    raise DecodeError("bad continuation record")
                rec.parent = (rid, seq - 1)
                rec.rorigin = follow
            else:
                rec.right = bool(tag & F_RIGHT)
                if tag & F_ROOT:
                    if cid is None:
                        raise DecodeError("record appears before any container was selected")
                    rec.cid = cid
                    if not rec.right:
                        raise DecodeError("an element cannot be a left child of the list start")
                else:
                    rec.parent = _read_rel(r, table, rid, seq, True)
                if rec.right:
                    if not tag & F_END:
                        rec.rorigin = _read_rel(r, table, rid, seq, True)
                    follow = rec.rorigin
                else:
                    if tag & F_END:
                        raise DecodeError("bad flags on a left-child record")
                    follow = rec.parent
            if tag & F_DEL:
                rec.length = r.uint()
            elif kind == R_TEXT:
                rec.content = r.text()
                rec.length = len(rec.content)
            else:
                rec.content = [r.scalar() for _ in range(r.count())]
                rec.length = len(rec.content)
            if not 0 < rec.length <= MAX_RUN:
                raise DecodeError("bad run length")
            have_prev = True
        else:
            if tag & ~7:
                raise DecodeError("bad flags on a record")
            if cid is None:
                raise DecodeError("record appears before any container was selected")
            rec = Rec(kind, rid, seq, 1, cid)
            if kind == R_MAPSET:
                rec.key = r.text()
                rec.lamport = r.uint()
                rec.value = _read_value(r)
            elif kind == R_SETADD:
                rec.value = r.scalar()
            elif kind == R_INC:
                rec.value = r.sint()
            else:
                raise DecodeError(f"unknown record kind {kind}")
            have_prev = False
        recs.append(rec)
        seq += rec.length


# --------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------

S_CONT = 0x01  # same replica, next sequence number, right child of previous node
S_RIGHT = 0x02
S_DEL = 0x04
S_ROOT = 0x08
S_END = 0x10
S_PNEXT = 0x20  # left child whose parent is the node right after this run
S_RNEXT = 0x40  # right child whose right origin is the node right after this run
SECTION_END = 0xFF


def encode_snapshot(doc) -> bytes:
    w = Writer()
    w.raw(MAGIC_SNAPSHOT)
    log = doc._log
    rids = sorted(rid for rid, items in log.items() if items)
    index = {rid: i for i, rid in enumerate(rids)}
    ref = index.__getitem__
    w.uint(len(rids))
    for rid in rids:
        w.uint(rid)
        w.uint(len(log[rid]))
    w.uint(doc.lamport)

    # Group map/set/counter items by container in one pass over the log.
    grouped: dict[Container, list] = {}
    for rid in rids:
        for item in log[rid]:
            if type(item) is not Node:
                grouped.setdefault(item.container, []).append(item)

    # Named roots first, then nested containers as their creating map entry
    # is written, so a loader always meets a parent before its children.
    named = [c for c in doc._containers.values() if _is_named(c)]
    queue = sorted(named, key=lambda c: c.cid)
    for container in queue:  # the list grows while we iterate
        if not container.count:
            continue
        w.byte(container.kind)
        cid = container.cid
        if _is_named(container):
            w.byte(1)
            w.text(cid[0])
        else:
            w.byte(0)
            w.uint(index[cid[0]])
            w.uint(cid[1])
        kind = container.kind
        if kind <= K_ARRAY:
            _snapshot_sequence(w, container, ref, rids[0])
            continue
        items = grouped.get(container, ())
        w.uint(len(items))
        for item in items:
            w.uint(index[item.rid])
            w.uint(item.seq)
            if kind == K_MAP:
                w.uint(item.lamport)
                w.text(item.key)
                _write_value(w, item.value)
                if isinstance(item.value, Container):
                    queue.append(item.value)
            elif kind == K_SET:
                w.byte(1 if item.deleted else 0)
                w.scalar(item.elem)
            else:
                w.sint(item.delta)
    w.byte(SECTION_END)
    w.raw(zlib.crc32(w.buf).to_bytes(4, "little"))
    return w.getvalue()


def _is_named(container) -> bool:
    return type(container.cid[0]) is str


def _snapshot_sequence(w: Writer, container, ref, first_rid: int) -> None:
    seq = container._seq
    is_text = container.kind == K_TEXT
    root = seq.root
    records = Writer()
    count = 0
    nodes = list(seq.iter_nodes())
    n = len(nodes)
    prev = None
    follow = None
    i = 0
    while i < n:
        node = nodes[i]
        deleted = node.value is DELETED
        cont = (
            prev is not None
            and node.parent is prev
            and node.right_side
            and node.rid == prev.rid
            and node.seq == prev.seq + 1
            and node.rorigin is follow
        )
        if not cont:
            follow = node.rorigin if node.right_side else node.parent
        last = node
        j = i + 1
        stop = min(n, i + MAX_RUN)
        while j < stop:
            nxt = nodes[j]
            if (
                nxt.parent is not last
                or not nxt.right_side
                or nxt.rid != last.rid
                or nxt.seq != last.seq + 1
                or nxt.rorigin is not follow
                or (nxt.value is DELETED) is not deleted
            ):
                break
            last = nxt
            j += 1
        tag = S_DEL if deleted else 0
        if cont:
            records.byte(tag | S_CONT)
        else:
            parent = node.parent
            after = nodes[j] if j < n else None  # node right after this run
            rid = node.rid
            number = node.seq
            if node.right_side:
                tag |= S_RIGHT
                if parent is root:
                    tag |= S_ROOT
                if node.rorigin is None:
                    tag |= S_END
                elif node.rorigin is after:
                    tag |= S_RNEXT
            elif parent is after:
                tag |= S_PNEXT
            records.byte(tag)
            if prev is None:
                _write_rel(records, first_rid, 0, node, ref)
            else:
                _write_rel(records, prev.rid, prev.seq, node, ref)
            if not tag & (S_ROOT | S_PNEXT):
                _write_rel(records, rid, number, parent, ref)
            if node.right_side and not tag & (S_END | S_RNEXT):
                _write_rel(records, rid, number, node.rorigin, ref)
        if deleted:
            records.uint(j - i)
        elif is_text:
            records.text("".join([x.value for x in nodes[i:j]]))
        else:
            records.uint(j - i)
            for x in nodes[i:j]:
                records.scalar(x.value)
        prev = last
        i = j
        count += 1
    w.uint(count)
    w.raw(records.buf)


def decode_snapshot(doc, data: bytes) -> None:
    """Fill the empty document ``doc`` from snapshot bytes."""
    r = _open(data, MAGIC_SNAPSHOT, "snapshot")
    if len(data) < 9:
        raise DecodeError("snapshot is too short")
    body_end = len(data) - 4
    if zlib.crc32(data[:body_end]) != int.from_bytes(data[body_end:], "little"):
        raise DecodeError("snapshot checksum does not match (file is damaged or cut short)")
    r.end = body_end
    rids = []
    log = doc._log
    total = 0
    for _ in range(r.count(2)):
        rid = r.uint()
        size = r.uint()
        if rid in log and log[rid]:
            raise DecodeError("snapshot lists a replica twice")
        total += size
        if not size or total > MAX_SNAPSHOT_ITEMS:
            raise DecodeError("snapshot item counts are not plausible")
        rids.append(rid)
        log[rid] = [None] * size
    if len(set(rids)) != len(rids):
        raise DecodeError("snapshot lists a replica twice")
    doc.lamport = r.uint()

    def ref() -> tuple[int, int]:
        idx = r.uint()
        if idx >= len(rids):
            raise DecodeError("reference to a replica that is not in the table")
        return rids[idx], r.uint()

    def place(rid: int, seq: int, item) -> None:
        slots = log[rid]
        if seq >= len(slots) or slots[seq] is not None:
            raise DecodeError("snapshot item ID is out of range or repeated")
        slots[seq] = item

    seen = set()
    while True:
        kind = r.byte()
        if kind == SECTION_END:
            break
        if kind not in KIND_NAMES:
            raise DecodeError(f"unknown container kind {kind}")
        named = r.byte()
        if named == 1:
            container = doc._named(r.text(), kind)
        elif named == 0:
            container = doc._containers.get(ref())
            if container is None or container.kind != kind:
                raise DecodeError("snapshot section for a container that was never created")
        else:
            raise DecodeError("bad container marker in snapshot")
        if container in seen:
            raise DecodeError("snapshot has two sections for one container")
        seen.add(container)
        if kind <= K_ARRAY:
            _load_sequence(r, doc, container, rids)
            continue
        for _ in range(r.count(3)):
            rid, seq = ref()
            if kind == K_MAP:
                lamport = r.uint()
                key = r.text()
                value = _read_value(r)
                if type(value) is tuple:
                    value = doc._create_nested((rid, seq), value[1])
                item = MapEntry(rid, seq, container, key, value, lamport)
                if lamport > doc.lamport:
                    raise DecodeError("map entry clock is ahead of the snapshot clock")
            elif kind == K_SET:
                flag = r.byte()
                if flag > 1:
                    raise DecodeError("bad deleted flag in snapshot")
                item = SetAdd(rid, seq, container, r.scalar())
                item.deleted = bool(flag)
            else:
                item = Inc(rid, seq, container, r.sint())
            place(rid, seq, item)
            container._integrate(item)
    r.expect_end()
    for slots in log.values():
        if None in slots:
            raise DecodeError("snapshot is missing items its header promised")


def _load_sequence(r: Reader, doc, container, rids) -> None:
    seq = container._seq
    root = seq.root
    is_text = container.kind == K_TEXT
    nodes: list[Node] = []
    heads = []  # (index of head in nodes, count, parent ref, right-origin ref, cont)
    prev = None
    for _ in range(r.count()):
        tag = r.byte()
        if tag & 0x80:
            raise DecodeError("bad flags in a snapshot sequence record")
        right = bool(tag & S_RIGHT)
        pref = roref = None
        if tag & S_CONT:
            if prev is None or tag & ~(S_CONT | S_DEL):
                raise DecodeError("bad continuation record in snapshot")
            rid = prev.rid
            first = prev.seq + 1
            right = True
        else:
            if prev is None:
                rid, first = _read_rel(r, rids, rids[0], 0)
            else:
                rid, first = _read_rel(r, rids, prev.rid, prev.seq)
            if rid not in doc._log:
                raise DecodeError("reference to a replica that is not in the table")
            if right:
                if tag & S_PNEXT or (tag & S_END and tag & S_RNEXT):
                    raise DecodeError("bad flags on a right-child record")
                if not tag & S_ROOT:
                    pref = _read_rel(r, rids, rid, first)
                if not tag & (S_END | S_RNEXT):
                    roref = _read_rel(r, rids, rid, first)
            else:
                if tag & (S_ROOT | S_END | S_RNEXT):
                    raise DecodeError("bad flags on a left-child record")
                if not tag & S_PNEXT:
                    pref = _read_rel(r, rids, rid, first)
        if tag & S_DEL:
            length = r.uint()
            values = None
        elif is_text:
            values = r.text()
            length = len(values)
        else:
            values = [r.scalar() for _ in range(r.count())]
            length = len(values)
        if not 0 < length <= MAX_RUN:
            raise DecodeError("bad run length in snapshot")
        slots = doc._log[rid]
        if first + length > len(slots):
            raise DecodeError("snapshot item ID is out of range or repeated")
        start = len(nodes)
        parent = prev if tag & S_CONT else root
        for k in range(length):
            node = Node(
                rid, first + k, DELETED if values is None else values[k], parent, True, None
            )
            if slots[first + k] is not None:
                raise DecodeError("snapshot item ID is out of range or repeated")
            slots[first + k] = node
            if k or tag & S_CONT:
                parent.right = node if parent.right is None else _appended(parent.right, node)
            nodes.append(node)
            parent = node
        nodes[start].right_side = right
        heads.append((start, length, pref, roref, tag))
        prev = parent
    seq.load_nodes(nodes)
    container.count = len(nodes)
    follow = None
    log = doc._log
    for start, length, pref, roref, tag in heads:
        head = nodes[start]
        k = start
        if not tag & S_CONT:
            after = None
            if tag & (S_PNEXT | S_RNEXT):
                if start + length >= len(nodes):
                    raise DecodeError("snapshot record refers to a node after the last one")
                after = nodes[start + length]
            if tag & S_ROOT:
                parent = root
            else:
                parent = after if tag & S_PNEXT else _resolve(log, pref, seq)
                head.parent = parent
            if head.right_side:
                if tag & S_RNEXT:
                    follow = after
                else:
                    follow = None if roref is None else _resolve(log, roref, seq)
                parent.right = head if parent.right is None else _appended(parent.right, head)
                head.rorigin = follow
            else:
                follow = parent
                parent.left = head if parent.left is None else _appended(parent.left, head)
            k += 1
        if follow is not None:
            for node in nodes[k : start + length]:
                node.rorigin = follow


def _appended(slot, node):
    if type(slot) is list:
        slot.append(node)
        return slot
    return [slot, node]


def _resolve(log, ref, seq) -> Node:
    rid, number = ref
    slots = log.get(rid)
    node = slots[number] if slots is not None and number < len(slots) else None
    if type(node) is not Node or node.block is None or node.block.owner is not seq:
        raise DecodeError("snapshot reference does not point into the same sequence")
    return node
