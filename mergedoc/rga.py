"""A small textbook RGA list, kept only as a baseline for the checkers.

RGA (Replicated Growable Array) is the list CRDT that the Fugue paper's
Table 1 lists as proven free of forward interleaving but open to backward
interleaving. This is the usual formulation: every element has a timestamp
ID, an insert says "put me after element X", and when several elements were
inserted after the same X the one with the higher timestamp goes first.

It is deliberately simple (a flat Python list, linear scans). mergedoc does
not use it for anything except showing that the interleaving checker really
does find the anomaly the paper describes.
"""

from __future__ import annotations


class RgaList:
    def __init__(self, rid: int) -> None:
        self.rid = rid
        self.clock = 0
        self.elems: list[list] = []  # [id, value, deleted]
        self.known: set = set()

    # Local operations return an "op" tuple to hand to other replicas.

    def insert(self, index: int, value):
        visible = [e for e in self.elems if not e[2]]
        ref = visible[index - 1][0] if index > 0 else None
        self.clock += 1
        op = ("ins", (self.clock, self.rid), value, ref)
        self.apply(op)
        return op

    def delete(self, index: int):
        visible = [e for e in self.elems if not e[2]]
        op = ("del", visible[index][0])
        self.apply(op)
        return op

    def apply(self, op) -> bool:
        """Apply an op. Returns False if it refers to an element not seen yet."""
        if op[0] == "del":
            for elem in self.elems:
                if elem[0] == op[1]:
                    elem[2] = True
                    return True
            return False
        _, eid, value, ref = op
        if eid in self.known:
            return True
        if ref is None:
            at = 0
        else:
            for i, elem in enumerate(self.elems):
                if elem[0] == ref:
                    at = i + 1
                    break
            else:
                return False
        # Skip elements that were also placed here but carry a newer timestamp.
        while at < len(self.elems) and self.elems[at][0] > eid:
            at += 1
        self.elems.insert(at, [eid, value, False])
        self.known.add(eid)
        self.clock = max(self.clock, eid[0])
        return True

    def order(self) -> list:
        return [e[0] for e in self.elems]

    def visible(self) -> list:
        return [e[0] for e in self.elems if not e[2]]

    def values(self) -> list:
        return [e[1] for e in self.elems if not e[2]]
