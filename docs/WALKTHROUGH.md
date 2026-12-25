# mergedoc walkthrough

This is the "explain it to me like I have to explain it in an interview"
guide. It goes file by file, names the functions that matter, and ends with
five questions an interviewer is likely to ask, with honest answers.

## The problem in two sentences

Several people edit the same document on their own machines, sometimes
offline. When their edits meet, every copy must end up identical, without a
central server deciding who wins, and without the text turning into nonsense.

A data type that guarantees this is called a **CRDT** (conflict-free
replicated data type). mergedoc implements five of them and, more
importantly, a test rig that tries hard to break them.

## The one idea everything else hangs on

Every change is an **item** with an ID: `(replica, number)`. A replica
numbers its own items 0, 1, 2, ... with no gaps.

* "What do you have?" is then just a small table: replica → how many items.
  That table is the **state vector**.
* "What am I missing?" is: every item with a number at or above my count.
* "Did I already apply this?" is: is its number below my count?

Deletions are the one thing without a number. A deletion is just "item X is
gone", and saying it twice does no harm, so deletions travel as a set of ID
ranges (the **delete set**).

## File by file

### `mergedoc/codec.py` - bytes in, bytes out

* `Writer.uint` / `Reader.uint`: variable-length integers. Small numbers
  take one byte; each byte carries 7 bits and a "more follows" flag.
* `Writer.sint` / `Reader.sint`: "zigzag" encoding so small negative numbers
  are also short (0, -1, 1, -2 → 0, 1, 2, 3).
* `Writer.scalar` / `Reader.scalar`: one tagged value (null, bool, int,
  float, string, bytes).
* `Reader.count`: reads a count and checks the rest of the message is long
  enough to possibly hold that many things. This is why a 9-byte message
  cannot make the decoder allocate a trillion entries.
* Every read is bounds-checked and raises `DecodeError`. Strings use
  `surrogatepass` so even a broken half of an emoji round-trips.

### `mergedoc/sequence.py` - the text algorithm (FugueMax)

This is the heart. Two structures hold the same nodes:

1. **A tree**, which decides the order. Each character is a `Node` that is a
   left child or a right child of another node. Reading the tree "left
   children, me, right children" gives the text.
2. **A flat list cut into blocks** (`Block`), which makes lookups fast. Each
   block knows how many of its nodes are visible.

Key functions:

* `insert_local(index, values, rid, seq0)`: the paper's `insert`. Find the
  character to the left (`left`). If `left` has no right child yet, the new
  character becomes its right child. Otherwise it becomes the left child of
  the next character. The rest of a typed run chains to the right. The new
  nodes are spliced into the flat list right after `left`.
* `delete_local` / `delete_remote`: mark the node as `DELETED` (a
  "tombstone"). The node stays, because someone else may have typed next to
  it at the same time and their character needs a parent.
* `integrate(nodes)`: add characters typed on another replica. They name
  their parent, not an index. If the parent already has children on that
  side, `_left_sibling_index` / `_right_sibling_index` decide the order:
  * left siblings: by ID;
  * right siblings: the one whose **right origin** (the character that was
    to its right when it was typed) is later in the document goes first;
    ties by ID. This rule is the difference between Fugue and FugueMax.
* `_locate(index)`: "where is the 51,234th visible character?" Skip whole
  blocks using their visible counts, starting from a remembered cursor
  (`_cbi`, `_cbefore`) because real typing stays in one place.
* `_split`: a block that grows past 128 nodes is cut in half.
* `load_nodes`: build the blocks directly from a list that is already in
  order (used when loading a snapshot).
* `check()`: walk the tree the slow way (`traverse`) and compare it with the
  flat list, re-count everything, and verify sibling order. The simulator
  calls this constantly.

### `mergedoc/types.py` - the five data types

* `Text`, `Array`: thin wrappers over `Sequence`. They validate arguments,
  append the new nodes to the replica's log, and tell the document a local
  edit happened.
* `Map`: last-writer-wins. Every write is a `MapEntry` carrying a Lamport
  clock. `_wins` compares `(clock, replica)`; the higher pair wins. Deleting
  a key is a write of a "deleted" marker. `set_text`, `set_map`, ... create
  a nested container whose ID is the ID of the write that created it.
* `ORSet`: observed-remove set. Every `add` is a `SetAdd` item (its ID is
  the "tag"). `remove` deletes exactly the tags this replica can see, so an
  add it has not seen yet survives ("add wins").
* `Counter`: every increment is an `Inc` item; the value is their sum.
  Because item numbers make delivery exactly-once, a plain sum is enough.

### `mergedoc/doc.py` - one replica

* `Doc._log`: `{replica: [item0, item1, ...]}`. `log[r][n]` is item
  `(r, n)`, so the log is also the index from ID to object.
* `state_vector()`: the lengths of those lists.
* `apply_update(data)`: decode, then for each record call `_offer`.
* `_offer(rec)`: already have all of it → ignore. Have part of it → `trim`.
  Next in line and nothing missing → `_integrate`. Otherwise → `_stash` in
  the pending buffer.
* `_missing(rec)`: does it refer to a parent, right origin or container we
  do not have yet?
* `_drain()`: after anything is integrated, keep retrying buffered records
  until none fits.
* `_delete_range` / `_buffer_delete`: apply a deletion, or remember it if
  its target has not arrived.
* `encode_update(since)`: everything the other side lacks, plus the full
  delete set.
* `transact()` / `on_update()`: group local edits and emit one update.
* `save()` / `load()` / `save_file()` / `load_file()`: snapshots.
  `save_file` writes a temp file and renames it, so a crash never leaves a
  half-written file.
* `check()` and `stats()`: diagnostics.

### `mergedoc/encoding.py` - the two binary formats

* **Update** (`encode_update`, `decode_update`): items grouped by replica in
  number order, so IDs are implicit. A typed run is one record: a tag byte,
  where it hangs, then the characters as UTF-8. Deleted runs are a bare
  count. References are written relative to the item's own ID
  (`_write_rel`), so "the character I typed just before" is one byte.
* `Rec`: a decoded record that has not been merged yet. `Rec.trim` drops a
  prefix we already have.
* **Snapshot** (`encode_snapshot`, `decode_snapshot`, `_load_sequence`):
  sequences are written in document order, so loading is: create nodes in
  order, cut into blocks, then a second pass that hooks up parents. No
  searching, no buffering. A CRC-32 at the end catches damage.

### `mergedoc/oracle.py` - what "correct" means, independently

`check_maximal_non_interleaving(order, origins)` implements Definition 4 of
the Fugue paper from the outside: it only needs the final order of IDs and,
for each element, which elements were to its left and right when it was
typed. It knows nothing about trees. That independence is the point: the
checker cannot share a bug with the code it checks.

### `mergedoc/sim.py` - the simulator

* `Simulation.__init__`: N documents, a fake network, and the simulator's
  own record of what should be true.
* `_sender` / `_enqueue` / `_deliver`: the network. Messages are dropped,
  duplicated, and delayed by a random number of steps (which reorders them).
  `island` models partitions.
* `_edit_*`: random edits; each one checks its local effect and updates the
  record.
* `_pair_sync`, `_reload`: a state-vector sync between two replicas; a
  save-to-bytes-and-load cycle.
* `_audit`: every 20 steps, replicas that have applied the same items and
  deletions must be equal right now.
* `_final_checks` / `_check_content`: after healing and syncing, compare
  everything with everything.
* `PROFILES`: "lossy" (hostile, relies on repair sync) and "reorder" (no
  loss, no repair: the live updates alone must be enough).

### `mergedoc/mutants.py` - planted bugs

Nine context managers that each replace one method with a plausible mistake.
`hunt(mutant, max_seeds)` runs seeds until the simulator objects.

### `mergedoc/rga.py` and `mergedoc/interleave.py`

A 75-line textbook RGA and a small harness that feeds identical typing
sessions to RGA, FugueMax, and FugueMax-with-the-plain-Fugue-bug, and counts
which rules of the oracle each one breaks.

### `mergedoc/trace.py`, `mergedoc/bench.py`

Parse the public keystroke trace (`parse_trace`), download it safely
(`fetch_trace`: HTTPS, one allowlisted host, size cap, pinned SHA-256,
bounded retries), and measure (`run_bench`). Every benchmark stage compares
its text with the trace's own final text before its number is reported.

### `mergedoc/net.py`, `mergedoc/editor.py`, `mergedoc/demo.py`

* `Relay`: asyncio TCP server that keeps its own `Doc`, merges every update
  and forwards the same bytes to everyone else.
* `EditorClient`: a `Doc` plus a socket and a reader thread. Offline edits
  just stay local; on reconnect both sides swap state vectors.
* `Editor`: the line-based terminal UI (`i POS TEXT`, `d POS`, `off`, `on`).
* `run_demo`: starts real editor processes and drives them through stdin.

### `mergedoc/cli.py`

Argument parsing, one function per subcommand, and one place (`main`) that
turns expected failures into a single line on stderr with exit code 2.

## Five likely interview questions

**1. Why do all replicas end up with the same text, whatever order updates
arrive in?**

Because the text is a pure function of a *set*: the set of nodes (each with
a fixed parent, side and right origin) plus the set of deleted IDs. Sets do
not have an order of arrival. The only place order could sneak in is between
siblings, and siblings are sorted by a rule that only uses facts every
replica agrees on (IDs, and the position of right origins). The pending
buffer makes sure a node is only added once its parent is there. I did not
prove this formally; the paper does, and my evidence is the simulator: tens
of thousands of random delivery orders with byte-identical results, and a
"siblings in arrival order" bug that it catches on the first seed.

**2. What is interleaving and why pick FugueMax over RGA or YATA?**

If I type "milk" and you type "eggs" at the same spot while offline, the
merge should be "milkeggs" or "eggsmilk", never "meiglgks". Many algorithms
allow that mixing in some cases. The Fugue paper's survey table lists RGA as
safe for forward typing but not for backward typing (inserting repeatedly at
the same position, like prepending list items), and Yjs/YATA as having a
multi-replica backward case. FugueMax is the variant the paper proves
"maximally non-interleaving". Plain Fugue is simpler and almost as good; I
chose FugueMax because it gave me an exact rule to test against, and then
planted plain Fugue's sibling order as a bug to see if my checker could tell
them apart. It can, though it takes a few hundred random stories because
the case is rare.

**3. Tombstones never go away. Isn't that a memory leak?**

Yes, in the sense that the structure only grows. A deleted character keeps
its node (about 150 bytes in this Python implementation) because another
replica may still attach something to it. What I do drop is the *content*:
neither format ever writes deleted text. Real systems go further: Yjs merges
runs of characters into one object and replaces deleted runs with a tiny
length-only marker, which is how it gets to a few MB where I use about 27 MB
on the same trace. Safely removing tombstones entirely needs to know that
every replica has seen the deletion, which needs membership tracking that
this project does not have.

**4. How do you know the simulator itself is any good?**

Three ways. First, the planted bugs: nine realistic mistakes, each caught.
One of them (deletes that arrive early being dropped) survived my first
version of the simulator, because the final repair sync always resends the
full delete set and hid the damage. That is why there is a second network
profile with no loss and no repair, where live updates alone must converge.
Second, the oracle for interleaving is written against the paper's
definition, not against my tree, and it flags a textbook RGA in most
sessions. Third, everything is seeded, so a failure is a seed number you can
replay. What it does not do: it is random testing, not model checking, so it
shows the absence of bugs it happened to look for, not the absence of bugs.

**5. What would you change to run this in production?**

Rewrite the hot path in a compiled language and store runs instead of
single characters (the memory and load-time gap). Make the pending buffer an
index instead of a dict that is rescanned. Add authentication and
per-document access control to the relay, and backpressure. Add a way to
garbage-collect tombstones for known, bounded groups of replicas. Add undo,
cursors/selections that move with edits, rich-text formatting, and lists of
nested objects. And check replica-ID collisions rather than trusting 48
random bits.
