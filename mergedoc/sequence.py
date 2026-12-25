"""FugueMax: the list CRDT behind Text and Array.

This follows Algorithm 1 and Definition 6 of Weidner and Kleppmann, "The Art
of the Fugue: Minimizing Interleaving in Collaborative Text Editing" (2023).

The idea in one paragraph
-------------------------
Every element is a node in a tree. A node is either a *left* child or a
*right* child of its parent, and the list order is the in-order walk of the
tree: left children, the node itself, right children. To insert between two
neighbours ``L`` and ``R`` a replica creates one node: a right child of ``L``
if ``L`` has no right children yet, otherwise a left child of ``R``. Deleting
only marks the node (a "tombstone"); it stays in the tree because other
replicas may still hang new nodes off it. Two replicas that hold the same set
of nodes hold the same tree, so they read the same list, whatever order the
nodes arrived in.

Sibling order is the only place concurrent inserts can meet:

* left siblings are ordered by ID;
* right siblings are ordered by *reverse position of their right origin*
  (the element that followed the insertion point when the element was
  typed), then by ID. That second rule is what makes this FugueMax rather
  than plain Fugue, and it is what the paper proves "maximally
  non-interleaving".

How it is stored
----------------
Walking a tree to find "the 51,234th visible character" would be far too
slow, so the same nodes are also kept in a flat list in document order, cut
into small blocks. Each block knows how many of its nodes are visible, which
turns an index lookup into "skip whole blocks, then look inside one". Each
node remembers its block, so a remote insert (which names its parent, not an
index) finds its place without any index arithmetic at all.
"""

from __future__ import annotations

from collections.abc import Iterator
from collections.abc import Sequence as SequenceABC

MAX_BLOCK = 128  # a block is split in two when it grows past this many nodes
LOAD_BLOCK = 96  # fill level used when building blocks from a snapshot


class _Deleted:
    """Singleton stored as a node's value once the element is deleted."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<deleted>"


DELETED = _Deleted()


class Node:
    """One list element (one character of a Text)."""

    __slots__ = ("rid", "seq", "value", "parent", "right_side", "rorigin", "left", "right", "block")

    def __init__(self, rid, seq, value, parent, right_side, rorigin):
        self.rid = rid  # replica that created the element
        self.seq = seq  # that replica's sequence number; (rid, seq) is the ID
        self.value = value  # the character/value, or DELETED
        self.parent = parent  # tree parent (the sequence's root sentinel at top level)
        self.right_side = right_side  # True: right child of parent; False: left child
        self.rorigin = rorigin  # right children only: right origin node, None = end of list
        self.left = None  # left children: None, one Node, or a list of Nodes
        self.right = None  # right children: same representation
        self.block = None  # the Block that currently holds this node

    def __repr__(self) -> str:
        return f"Node({self.rid}:{self.seq} {self.value!r})"


class Block:
    """A slice of the flat document-order list."""

    __slots__ = ("items", "live", "owner")

    def __init__(self, items, live, owner):
        self.items = items  # nodes in document order, tombstones included
        self.live = live  # how many of them are visible
        self.owner = owner  # the Sequence this block belongs to


def children(slot) -> SequenceABC:
    """Normalise a child slot (None / Node / list) to something iterable."""
    if slot is None:
        return ()
    if type(slot) is list:
        return slot
    return (slot,)


class Sequence:
    """A FugueMax list: a tree for ordering plus blocks for fast indexing."""

    __slots__ = ("root", "blocks", "length", "total", "_cbi", "_cbefore", "container")

    def __init__(self, container=None) -> None:
        self.root = Node(-1, -1, DELETED, None, True, None)
        self.blocks = [Block([], 0, self)]
        self.length = 0  # visible elements
        self.total = 0  # all elements, tombstones included
        # Cursor cache: block index and number of visible elements before it.
        # Real editing is local, so the next lookup usually starts here.
        self._cbi = 0
        self._cbefore = 0
        self.container = container

    # ------------------------------------------------------------------ reads

    def iter_nodes(self) -> Iterator[Node]:
        """All nodes in document order, tombstones included."""
        for block in self.blocks:
            yield from block.items

    def values(self) -> list:
        return [n.value for b in self.blocks for n in b.items if n.value is not DELETED]

    def node_at(self, index: int) -> Node:
        bi, pos = self._locate(index)
        return self.blocks[bi].items[pos]

    def _locate(self, index: int) -> tuple[int, int]:
        """Find the ``index``-th visible element: (block index, position in block)."""
        blocks = self.blocks
        bi = self._cbi
        before = self._cbefore
        if index < before:
            if index < before >> 1:
                bi = 0
                before = 0
            else:
                while index < before:
                    bi -= 1
                    before -= blocks[bi].live
        block = blocks[bi]
        while index >= before + block.live:
            before += block.live
            bi += 1
            block = blocks[bi]
        self._cbi = bi
        self._cbefore = before
        k = index - before
        items = block.items
        if block.live == len(items):
            return bi, k
        if k > block.live >> 1:  # closer to the end: scan backwards
            k = block.live - k
            pos = len(items)
            while True:
                pos -= 1
                if items[pos].value is not DELETED:
                    k -= 1
                    if not k:
                        return bi, pos
        for pos, node in enumerate(items):
            if node.value is not DELETED:
                if not k:
                    return bi, pos
                k -= 1
        raise AssertionError("block live count is out of sync")  # pragma: no cover

    # ----------------------------------------------------------- local edits

    def insert_local(self, index: int, values, rid: int, seq0: int) -> list[Node]:
        """Insert ``values`` so they start at visible ``index``.

        Returns the new nodes; ``nodes[k]`` has ID ``(rid, seq0 + k)``.
        This is ``insert`` in Algorithm 1 of the paper, applied once for the
        first value; every later value is typed directly after the previous
        one, which is always a fresh node with no right children.
        """
        blocks = self.blocks
        if index == 0:
            left = self.root
            bi = 0
            pos = 0
            self._cbi = 0
            self._cbefore = 0
        else:
            bi, pos = self._locate(index - 1)
            left = blocks[bi].items[pos]
            pos += 1
        block = blocks[bi]
        items = block.items
        if pos < len(items):
            right_origin = items[pos]
        elif bi + 1 < len(blocks):
            right_origin = blocks[bi + 1].items[0]
        else:
            right_origin = None

        if self._use_right_child(left):
            head = Node(rid, seq0, values[0], left, True, right_origin)
            left.right = head
        else:
            # ``left`` already has right children, so the next node in the
            # walk (right_origin) is a descendant of it with no left children.
            head = Node(rid, seq0, values[0], right_origin, False, None)
            if right_origin.left is not None:  # pragma: no cover - cannot happen
                raise AssertionError("right origin unexpectedly has left children")
            right_origin.left = head
        head.block = block
        nodes = [head]
        prev = head
        for k in range(1, len(values)):
            node = Node(rid, seq0 + k, values[k], prev, True, right_origin)
            node.block = block
            prev.right = node
            nodes.append(node)
            prev = node
        count = len(nodes)
        if count == 1:
            items.insert(pos, head)
        else:
            items[pos:pos] = nodes
        block.live += count
        self.length += count
        self.total += count
        if len(items) > MAX_BLOCK:
            self._split(bi)
        return nodes

    def _use_right_child(self, left: Node) -> bool:
        """Line 25 of Algorithm 1: right child iff ``left`` has no right children."""
        return left.right is None

    def delete_local(self, index: int, count: int) -> list[Node]:
        """Tombstone ``count`` visible elements starting at ``index``."""
        blocks = self.blocks
        bi, pos = self._locate(index)
        block = blocks[bi]
        items = block.items
        out = []
        while count:
            if pos >= len(items):
                bi += 1
                block = blocks[bi]
                items = block.items
                pos = 0
                continue
            node = items[pos]
            if node.value is not DELETED:
                node.value = DELETED
                block.live -= 1
                out.append(node)
                count -= 1
            pos += 1
        self.length -= len(out)
        return out

    # ---------------------------------------------------------- remote edits

    def delete_remote(self, node: Node) -> bool:
        """Tombstone a node named by ID. Deleting twice is a no-op."""
        if node.value is DELETED:
            return False
        node.value = DELETED
        block = node.block
        block.live -= 1
        self.length -= 1
        if block is not self.blocks[self._cbi]:
            self._cbi = 0
            self._cbefore = 0
        return True

    def integrate(self, nodes: list[Node]) -> None:
        """Add a run of nodes created elsewhere ("on delivering insert").

        ``nodes[0]`` carries its parent, side and right origin. Every later
        node is the right child of the one before it. Only the first node can
        meet siblings, so only it needs the sibling-order rules.
        """
        head = nodes[0]
        parent = head.parent
        anchor = None  # insert right after this node ...
        before = None  # ... or right before this one; both None = list start
        if head.right_side:
            slot = parent.right
            if slot is None:
                parent.right = head
                anchor = parent
            else:
                sibs = slot if type(slot) is list else [slot]
                i = self._right_sibling_index(head, sibs)
                anchor = parent if i == 0 else _last_of_subtree(sibs[i - 1])
                sibs.insert(i, head)
                parent.right = sibs
        else:
            slot = parent.left
            if slot is None:
                parent.left = head
                before = parent
            else:
                sibs = slot if type(slot) is list else [slot]
                i = self._left_sibling_index(head, sibs)
                if i == 0:
                    before = _first_of_subtree(sibs[0])
                else:
                    anchor = _last_of_subtree(sibs[i - 1])
                sibs.insert(i, head)
                parent.left = sibs

        if before is not None:
            block = before.block
            pos = block.items.index(before)
        elif anchor is self.root:
            block = self.blocks[0]
            pos = 0
        else:
            block = anchor.block
            pos = block.items.index(anchor) + 1
        prev = head
        for node in nodes:
            node.block = block
            if node is not head:
                prev.right = node
                prev = node
        items = block.items
        items[pos:pos] = nodes
        count = len(nodes)
        self.total += count
        if head.value is not DELETED:  # a run is all-live or all-deleted
            block.live += count
            self.length += count
        self._cbi = 0
        self._cbefore = 0
        if len(items) > MAX_BLOCK:
            self._split(self.blocks.index(block))

    def _left_sibling_index(self, head: Node, sibs: list[Node]) -> int:
        """Left siblings are kept in ID order (lines 36-37 of Algorithm 1)."""
        key = (head.rid, head.seq)
        for i, sib in enumerate(sibs):
            if key < (sib.rid, sib.seq):
                return i
        return len(sibs)

    def _right_sibling_index(self, head: Node, sibs: list[Node]) -> int:
        """FugueMax order for right siblings (Definition 6 of the paper).

        Siblings whose right origin is *later* in the list come first; ties
        are broken by ID. "End of list" counts as the latest position.
        """
        key = (head.rid, head.seq)
        mine = self._position(head.rorigin)
        for i, sib in enumerate(sibs):
            if sib.rorigin is head.rorigin:
                if key < (sib.rid, sib.seq):
                    return i
            elif mine > self._position(sib.rorigin):
                return i
        return len(sibs)

    def _position(self, node: Node | None) -> tuple[float, int]:
        """A sortable document position for a node (None = end of list)."""
        if node is None:
            return (float("inf"), 0)
        block = node.block
        return (self.blocks.index(block), block.items.index(node))

    # -------------------------------------------------------------- plumbing

    def _split(self, bi: int) -> None:
        """Cut an over-full block into pieces of at most LOAD_BLOCK nodes."""
        block = self.blocks[bi]
        items = block.items
        if len(items) <= 2 * MAX_BLOCK:
            cut = len(items) >> 1
            pieces = [items[:cut], items[cut:]]
        else:
            pieces = [items[i : i + LOAD_BLOCK] for i in range(0, len(items), LOAD_BLOCK)]
        block.items = pieces[0]
        block.live = _count_live(pieces[0])
        fresh = []
        for piece in pieces[1:]:
            new_block = Block(piece, _count_live(piece), self)
            for node in piece:
                node.block = new_block
            fresh.append(new_block)
        self.blocks[bi + 1 : bi + 1] = fresh

    def load_nodes(self, nodes: list[Node]) -> None:
        """Install nodes that are already in document order (snapshot load)."""
        blocks = []
        live_total = 0
        for i in range(0, len(nodes), LOAD_BLOCK):
            piece = nodes[i : i + LOAD_BLOCK]
            block = Block(piece, _count_live(piece), self)
            for node in piece:
                node.block = block
            live_total += block.live
            blocks.append(block)
        self.blocks = blocks or [Block([], 0, self)]
        self.length = live_total
        self.total = len(nodes)
        self._cbi = 0
        self._cbefore = 0

    def traverse(self) -> list[Node]:
        """The in-order walk of the tree, done the slow, obvious way.

        Used only to check that the tree and the flat blocks agree.
        """
        out = []
        root = self.root
        stack = [(root, False)]
        while stack:
            node, left_done = stack.pop()
            if not left_done:
                stack.append((node, True))
                for child in reversed(children(node.left)):
                    stack.append((child, False))
            else:
                if node is not root:
                    out.append(node)
                for child in reversed(children(node.right)):
                    stack.append((child, False))
        return out

    def check(self) -> None:
        """Raise AssertionError if any internal invariant is broken."""
        flat = list(self.iter_nodes())
        walk = self.traverse()
        if len(flat) != len(walk) or any(a is not b for a, b in zip(flat, walk, strict=True)):
            raise AssertionError("flat order differs from the tree walk")
        if self.total != len(flat):
            raise AssertionError("total count is wrong")
        live = 0
        for block in self.blocks:
            if block.owner is not self:
                raise AssertionError("block has the wrong owner")
            if not block.items and len(self.blocks) > 1:
                raise AssertionError("empty block")
            if block.live != _count_live(block.items):
                raise AssertionError("block live count is wrong")
            live += block.live
            for node in block.items:
                if node.block is not block:
                    raise AssertionError("node points at the wrong block")
        if live != self.length:
            raise AssertionError("visible length is wrong")
        if self.root.left is not None:
            raise AssertionError("root has left children")
        for node in flat:
            if node.right_side:
                if node not in children(node.parent.right):
                    raise AssertionError("right child missing from its parent")
            else:
                if node.rorigin is not None:
                    raise AssertionError("left child carries a right origin")
                if node not in children(node.parent.left):
                    raise AssertionError("left child missing from its parent")
            lefts = [(c.rid, c.seq) for c in children(node.left)]
            if lefts != sorted(lefts):
                raise AssertionError("left siblings are not in ID order")
        place = {id(node): i for i, node in enumerate(flat)}
        end = len(flat)
        for node in [self.root, *flat]:
            if type(node.right) is list:
                keys = [
                    (-(end if c.rorigin is None else place[id(c.rorigin)]), c.rid, c.seq)
                    for c in node.right
                ]
                if keys != sorted(keys):
                    raise AssertionError("right siblings are not in FugueMax order")


def _count_live(items) -> int:
    count = 0
    for node in items:
        if node.value is not DELETED:
            count += 1
    return count


def _last_of_subtree(node: Node) -> Node:
    """The last node of ``node``'s subtree in document order."""
    while True:
        slot = node.right
        if slot is None:
            return node
        node = slot[-1] if type(slot) is list else slot


def _first_of_subtree(node: Node) -> Node:
    """The first node of ``node``'s subtree in document order."""
    while True:
        slot = node.left
        if slot is None:
            return node
        node = slot[0] if type(slot) is list else slot
