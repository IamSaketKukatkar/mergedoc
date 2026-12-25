# mergedoc

**The data structures behind Google-Docs-style collaboration, written from
scratch, plus a simulator that scrambles the network to prove every copy of
the document still ends up identical.**

mergedoc is a small CRDT library: collaborative text (the FugueMax algorithm,
implemented from its paper), a last-writer-wins map, an add-wins set and a
counter, which nest into a JSON-like document. It has a compact binary format,
delta sync, a relay with terminal editors that survive going offline, and a
deterministic simulator that is the real centre of the project. About 5,000
lines of Python with **no runtime dependencies**.

[![CI](https://github.com/IamSaketKukatkar/mergedoc/actions/workflows/ci.yml/badge.svg)](https://github.com/IamSaketKukatkar/mergedoc/actions/workflows/ci.yml)

## Headline result

On 25 Dec 2026 mergedoc replayed **all 259,778 keystrokes of a real research
paper being written** (the public `automerge-perf` trace) and produced the
paper's final text exactly, character for character.

* Replay: **0.48 s** (about 538,000 edits/s); 1.45 s when it also
  encodes one network update per keystroke (**17.3 bytes per update**).
* Whole document as one update: **142,958 bytes** for 104,852 characters of
  text (36% overhead). Snapshot file: 166,000 bytes.
* A second replica fed those 259,778 updates, a replica loaded from the
  snapshot, and a replica built from the single full update all produce
  **byte-identical** snapshots.
* Memory is the weak spot: **27.5 MB** of Python heap, 8 to 9 times what Yjs
  reports for the same trace.

And the part that matters more than speed: **20,000 randomized
fault-injection runs** (2,968,018 edits, 6,152,247 messages
delivered, 518,659 lost, 977,606 duplicated, 47,809 network
partitions) ended with **0 failed checks**, and **all 9 deliberately planted
bugs were caught**.

Machine: MacBook, Apple M5 (10 cores, 16 GB), macOS 26.6, CPython 3.12.16, on
AC power with Low Power Mode off. The machine was **busy with other work**
during the timed run (load average about 6 on 10 cores), so the times above
are pessimistic; see [Real results](#real-results) for details.

## Why this exists

Two people open the same document. One is on a train with no signal. Both
type. Later the train reaches a station. What should the document say?

The old answer is a central server that puts everyone's edits in one order
(operational transformation, as in Google Docs). The newer answer is to make
the data structure itself mergeable, so any two copies can be combined, in any
order, any number of times, and always give the same result. Such a structure
is a **CRDT** (conflict-free replicated data type). CRDTs are what "local-first"
apps and tools like Figma-style multiplayer are built on.

The catch is that CRDT bugs are timing bugs. Everything works until one
message arrives before another, or twice, or a delete overtakes the insert it
refers to. You cannot find those by clicking around. So this project is two
things of roughly equal size:

1. **The library**: the algorithms, from the papers.
2. **The proof that it works**: a simulator that replays thousands of random
   "stories" (edits, lost and duplicated messages, partitions, reconnects,
   save/load cycles) and checks the results against an independent record of
   what should have happened. To show the checks are not just saying "fine",
   nine realistic bugs are planted one at a time and the simulator has to
   catch each of them.

## Quick start

```bash
pip install -e .                    # Python 3.11+, nothing else needed

mergedoc sim --seeds 1000           # 2,000 random fault-injection stories
mergedoc mutants                    # plant 9 bugs; each must be caught
mergedoc interleave                 # FugueMax vs plain Fugue vs textbook RGA
mergedoc demo                       # relay + 3 editor processes go offline and converge

mergedoc fetch-trace                # download the public 4.5 MB keystroke trace
mergedoc bench --trace editing-trace.js
```

Three terminals, editing one document by hand:

```bash
mergedoc relay                      # terminal 1
mergedoc edit --name alice          # terminal 2
mergedoc edit --name bob            # terminal 3
```

```text
alice> a Hello
[alice online] 'Hello'
alice> off                          # pull the plug
alice> i 0 Offline edit:
bob>   a  world                     # bob keeps typing meanwhile
alice> on                           # plug back in: both show the same text
```

As a library:

```python
from mergedoc import Doc

alice, bob = Doc(), Doc()
alice.get_text("notes").insert(0, "Hello")
bob.apply_update(alice.encode_update())          # full sync

bob.get_text("notes").insert(5, " world")        # both edit "offline"
alice.get_text("notes").insert(0, ">> ")

# Delta sync: each side sends only what the other one lacks.
alice.apply_update(bob.encode_update(alice.state_vector()))
bob.apply_update(alice.encode_update(bob.state_vector()))
assert str(alice.get_text("notes")) == str(bob.get_text("notes")) == ">> Hello world"

doc = alice.get_map("doc")                       # JSON-like nesting
doc.set("title", "Plan")
doc.set_orset("tags").add("draft")
doc.set_counter("votes").increment(3)
alice.save_file("plan.mdoc")                     # atomic write
```

## Real results

Everything in this section was run on **25 Dec 2026** on the machine described
above. Raw output is in [`docs/results/`](docs/results/) and
[`scripts/reproduce.sh`](scripts/reproduce.sh) re-runs all of it.

### 1. The simulator: 20,000 stories, 0 failures

```text
$ mergedoc sim --seeds 10000
lossy    10000 stories, 1,368,018 edits, 2,311,439 messages delivered (209,968 duplicates), 518,659 lost, 47,809 partitions, 54,055 syncs, 24,174 save/load cycles -> 0 failed
reorder  10000 stories, 1,600,000 edits, 3,840,808 messages delivered (767,638 duplicates), 0 lost, 0 partitions, 0 syncs, 0 save/load cycles -> 0 failed
all checks passed in 388.17 s
```

One "story" is 3 replicas and 160 random steps. There are two network
profiles:

* **lossy**: 5% of messages vanish, 10% arrive twice, every message is up to
  10 steps late (so they overtake each other), the network splits into islands
  and heals, pairs of replicas run state-vector syncs, and replicas are saved
  to bytes and loaded back mid-story.
* **reorder**: nothing is lost, but 25% of messages are duplicated, delays go
  up to 30 steps, and there is **no repair sync at all**. Here the live
  updates alone must be enough, which is what really tests the buffers for
  early arrivals.

What is checked (in [`mergedoc/sim.py`](mergedoc/sim.py)):

| Check | Meaning |
| --- | --- |
| convergence | after healing and syncing, every replica has the same content **and byte-identical snapshots** |
| consistency along the way | whenever two replicas have applied the same items and deletions, they are equal at that moment (strong eventual consistency) |
| local intent | an edit has exactly its obvious effect on the replica that made it |
| nothing lost, nothing back | every typed element exists exactly once; deleted ones never reappear |
| order is stable | once two elements are in an order, no replica ever shows them the other way round |
| no interleaving | the text satisfies all three rules of *maximal non-interleaving* (next section) |
| type rules | counter = sum of increments; set = add wins; map = highest (clock, replica) wins |
| invariants | internal tree, blocks and counts agree; snapshots and full updates round-trip |

### 2. Planted bugs: 9 of 9 caught

A test suite that never fails could simply be blind. So each of these bugs is
switched on, one at a time, and the simulator has to object:

```text
$ mergedoc mutants
planted bug           caught  after     by check                what the bug is
plain-fugue-order     yes     34 runs   invariant               right siblings ordered by ID only (plain Fugue instead of FugueMax)
arrival-order         yes     1 run     consistency             concurrent siblings kept in the order they happened to arrive
no-left-children      yes     1 run     invariant               insert always hangs the new element to the right of its left neighbour
early-delete-dropped  yes     2 runs    live-updates            a delete that arrives before its target is thrown away instead of kept
sync-off-by-one       yes     1 run     stuck                   delta sync sends items after the peer's count plus one
lww-no-tiebreak       yes     1 run     consistency             map compares clocks only, so equal clocks go to whoever arrived first
clock-not-merged      yes     1 run     local-intent            a replica does not advance its clock when it sees a remote map write
remove-by-value       yes     2 runs    live-updates            set removal also removes additions the remover had not seen
duplicate-increment   yes     1 run     snapshot                a counter increment delivered twice is counted twice
9 of 9 planted bugs caught
```

Two things worth knowing:

* `early-delete-dropped` **survived the first version of the simulator**. The
  final repair sync always resends the full delete set, which quietly fixed
  the damage before the checks ran. Adding the "reorder" profile (no repair
  allowed) closed that hole. The planted bugs earned their keep by finding a
  bug in the test rig.
* `plain-fugue-order` is the subtle one: it turns FugueMax into plain Fugue,
  which the paper says "falls slightly short" of the guarantee in rare cases.
  Nothing diverges. Here it is caught by the internal check that right
  siblings are in FugueMax order. The more interesting question is whether a
  black-box check can see it too, with no knowledge of the tree: it can, as
  the `plain-fugue` row in the next section shows (46 of 20,000 sessions).

### 3. Interleaving: FugueMax vs plain Fugue vs textbook RGA

"Interleaving" is when two people type at the same spot while offline and the
merge shuffles their text together.

```text
$ mergedoc interleave --sessions 20000
Two people each add three items to the top of a shared list while offline:
  FugueMax (mergedoc): ['bread', 'eggs', 'milk', 'plums', 'pears', 'apples']
  textbook RGA:        ['plums', 'bread', 'pears', 'eggs', 'apples', 'milk']

20000 random sessions of concurrent typing, sessions that break each rule:
  algorithm              diverged  forward  backward  tie-break
  fuguemax                      0        0         0          0
  plain-fugue                   0        0        46          0
  rga                           0        0     15862        n/a
```

The checker ([`mergedoc/oracle.py`](mergedoc/oracle.py)) implements
Definition 4 of the Fugue paper, including the exception from its Lemma 5. It
looks only at the final order and at what was next to each element when it was
typed, never at mergedoc's internals. The RGA here is a 75-line textbook
version written for this comparison ([`mergedoc/rga.py`](mergedoc/rga.py)); the
paper's Table 1 lists RGA as open to backward interleaving, and the table
above agrees. All three algorithms converge in every session; interleaving is
a quality problem, not a consistency problem.

### 4. A real paper, keystroke by keystroke

The trace is every keystroke Martin Kleppmann typed while writing the LaTeX
source of a paper: 182,315 inserts and 77,463 deletes, ending in 104,852
characters. `mergedoc fetch-trace` downloads it (pinned commit, SHA-256
checked).

```text
$ mergedoc bench --trace editing-trace.js --repeats 5
trace: 259,778 edits = 182,315 inserts + 77,463 deletes; final text 104,852 characters
python 3.12.16 (CPython) on macOS-26.6-arm64-arm-64bit, 10 CPUs, load average [6.27, 13.04, 11.95]
best of 5 runs for every timing

stage                                             time  notes
plain Python list (no CRDT), for scale          1777 ms  
replay all edits into a Text                     483 ms  537,987 edits/s
same, encoding one update per keystroke         1452 ms  178,948 edits/s, 17.3 bytes/update
second replica applies those updates            1539 ms  168,841 updates/s
save snapshot                                     38 ms  166,000 bytes
load snapshot                                    166 ms  
encode whole doc as one update                    32 ms  142,958 bytes
fresh replica applies that update                207 ms  

document: 182,315 elements kept, 77,463 of them tombstones, in 2,509 blocks
metadata on top of the 104,852-byte text: snapshot +61,148 bytes, full update +38,106 bytes
python heap held by the document: 27.5 MB after replay (151 bytes per element), 27.9 MB after loading the snapshot
peak resident memory of this process: 236 MB

check plain_list            ok
check replay                ok
check remote_apply          ok
check load                  ok
check full_update           ok
check identical_snapshots   ok
check invariants            ok
```

Every timing is only reported if that stage's text equals the trace's own
`finalText`, and the `identical_snapshots` check means four differently built
replicas agree byte for byte.

**About the load.** Other jobs were running on the machine all morning. The run
above started with a 1-minute load average of 6.27 on 10 cores, which is the
quietest I got. An earlier run of the same command at load average 26 took
roughly twice as long for every stage (998 ms replay, 3,012 ms with updates);
it is kept in
[`docs/results/bench-under-heavy-load.txt`](docs/results/bench-under-heavy-load.txt).
Sizes and memory are identical in both runs; only the times move. On an idle
machine the times should be somewhat better than shown, but I have no clean
measurement of that, so I do not quote one.

**How this compares with published numbers.** I did not run Yjs or Automerge
on this machine. The figures below are copied from two sources I opened; they
were measured on other hardware, in JavaScript/WebAssembly, by other harnesses.
Treat the comparison as "same data, same ballpark question", not a race.

| Same trace | mergedoc (this run) | Yjs | Automerge | Source for the others |
| --- | --- | --- | --- | --- |
| Encoded document | 142,958 B (update), 166,000 B (snapshot) | 159,929 B | 129,116 B | crdt-benchmarks README, B4 `docSize` |
| Bytes per keystroke update | 17.3 | 29 | 126 | Fugue paper, Table 3 |
| Load / parse the saved doc | 166 ms | 39 ms | 1,805 ms | crdt-benchmarks README, B4 `parseTime` |
| Memory held | 27.5 MB | 3.2 MB | not measured (WebAssembly heap) | crdt-benchmarks README, B4 `memUsed` |
| Replay time | 1.45 s (with per-key updates) | 5.7 s | 14.3 s | crdt-benchmarks README, B4 `time` |

* crdt-benchmarks ran on an Intel Core i5-8400 desktop (6 cores, 2.8 GHz) with
  Node 20.5, Yjs 13.6.11 and Automerge 2.1.10. The Fugue paper used a 4-core
  1.9 GHz Intel i7 machine and reports 39,000 ops/s for Yjs, 52,000 for
  Automerge-Wasm and 94,000 for the authors' own optimized Fugue.
* **Where the others are plainly better:** memory (Yjs holds this document in
  about 3 MB; mergedoc needs 27.5 MB because every character is its own Python
  object), load time, and Automerge's smaller file. They also do far more
  (see [Where it falls short](#where-it-falls-short-of-yjs-and-automerge)).
* **Where the numbers look good for mergedoc, be careful:** the replay time
  is from an Apple M5 against published numbers from much older Intel
  chips, and those harnesses do more work per edit (transactions,
  events). It says a pure-Python CRDT can be fast enough for interactive
  typing; it does not say mergedoc is faster than Yjs.
* The plain-Python-list row is slower than the CRDT because inserting into
  the middle of a 100,000-element list shifts everything after it; mergedoc's
  128-element blocks avoid that. It is a data-structure effect, not magic.

### 5. The demo: real processes, real sockets

```text
$ mergedoc demo
relay listening on 127.0.0.1:55293
started 3 editor processes: alice, bob, carol

1. everyone online: alice types a sentence
   all 3 editors show: 'The quick fox jumps over the dog.'

2. bob and carol go offline; everyone keeps editing
   alice (online)   -> 'The quick brown fox jumps over the dog.'
   bob (offline) -> 'The quick red fox jumps over the lazy cat.'
   carol (offline) -> 'Look! The quick fox jumps over the dog. Twice.'
   3 different versions of the document exist right now

3. the offline editors reconnect
   alice  67d577851f1a152e  'Look! The quick red brown fox jumps over the lazy cat. Twice.'
   bob    67d577851f1a152e  'Look! The quick red brown fox jumps over the lazy cat. Twice.'
   carol  67d577851f1a152e  'Look! The quick red brown fox jumps over the lazy cat. Twice.'

converged: all 3 processes hold byte-identical documents
```

`alice`, `bob` and `carol` are three separate Python processes talking to a
relay over TCP on 127.0.0.1. "red " and "brown " were typed at the same
position while offline; they end up side by side (which one comes first
depends on the random replica IDs), never mixed letter by letter.

## How it works

### Step 1: every change gets an ID

Each replica has a random 48-bit ID and numbers its own changes 0, 1, 2, ...
A change is an **item** with the ID `(replica, number)`. The document keeps a
**log**: for each replica, the list of its items in order. Three things fall
out of that for free:

* **State vector** = `{replica: how many items I have from it}`.
* **Delta sync** = "send me everything at or past these counts".
* **Idempotence** = an item whose number is below my count is a duplicate.

Deletions are not numbered. A deletion only says "item X is gone", and saying
it again is harmless, so deletions are sent as ranges of IDs (the **delete
set**). This is the same split Yjs makes.

### Step 2: text is a tree (FugueMax)

Every character is a node. A node is a *left child* or a *right child* of
another node, and the text is the in-order walk: left children, the node,
right children.

```text
type "ac"       then put "b" between        tree             text
                a and c
   a                 a                      a
    \                 \                      \
     c                 c                      c        ->    a b c
                      /                      /
                     b                      b
```

To insert between two neighbours L and R, a replica creates one node: a right
child of L if L has no right child yet, otherwise a left child of R. It then
tells the others "new node, this parent, this side". Because a node's place
depends only on its parent, two replicas with the same set of nodes have the
same tree, no matter what order the nodes arrived in.

Two people typing at the same spot create **siblings**. Each person's run of
characters hangs under their own sibling, so the runs stay whole: that is why
there is no interleaving. Siblings are ordered by rules every replica can
evaluate identically: left siblings by ID; right siblings by where their
*right origin* (the character that was to their right when typed) sits in the
document, later first, then by ID. That second rule is what the paper calls
FugueMax.

Deleting marks a node as a **tombstone**. It stays in the tree, invisible,
because someone may have typed next to it at the same moment.

### Step 3: make the tree fast

Finding "character 51,234" by walking a tree would be hopeless, so the same
nodes also sit in a flat list in document order, cut into blocks of up to 128.
Each block knows how many visible characters it holds. An index lookup skips
whole blocks, starting from where the last edit was (people type in one
place). A remote insert names its parent node, and each node remembers its
block, so it needs no index at all.

### Step 4: the other types

* **Map** (last-writer-wins): each write carries a Lamport clock (a counter
  that every replica keeps ahead of everything it has seen). The write with
  the highest `(clock, replica ID)` wins on every replica.
* **Set** (observed-remove): each `add` is an item; its ID is a unique tag.
  `remove` deletes exactly the tags the remover can see. An add it has not
  seen yet survives, so add beats a concurrent remove.
* **Counter**: each increment is an item. Since items are applied exactly
  once, the value is just the sum.
* **Nesting**: a map value can be a new text, array, map, set or counter. The
  new container's ID is the ID of the map write that created it.

### Step 5: arriving early

Updates can arrive in any order. An item that refers to something not here
yet (its parent character, its container, or simply the previous item from
the same replica) waits in a **pending buffer** and is retried whenever
something else lands. A deletion whose target has not arrived waits too.

### Step 6: the bytes

Items are grouped per replica in number order, so IDs are never written one by
one. A typed run is a single record: one tag byte, where it hangs, and the
characters as UTF-8. Deleted characters are written as a bare count with no
text. References are relative ("same replica, 1 item back" is one byte).

The **snapshot** file stores each sequence in document order with a CRC-32 at
the end. Loading it is one pass that appends nodes to blocks and a second
that connects parents: no position searches, no pending buffer, and no text
for deleted characters ever touches memory.

### Step 7: break it on purpose

Described above under [Real results](#real-results): the simulator, the
planted bugs, and the independent interleaving oracle.

## Design decisions and trade-offs

* **FugueMax, not RGA, YATA or plain Fugue.** The Fugue paper surveys text
  CRDTs and shows most of them can interleave. RGA (used by Automerge) is
  proven fine for forward typing but not backward; YATA (used by Yjs) has a
  multi-replica backward case. FugueMax is the one variant with a proof of
  "maximal non-interleaving", which gave me a precise property to test. The
  price over plain Fugue: every right-child run stores its right origin (a
  few extra bytes per run, one extra pointer per node).
* **Operations with IDs, state derived from them.** One mechanism (the log)
  gives state vectors, deltas and duplicate detection for all five types.
  The cost is that the log only grows.
* **Deletions as an unnumbered set.** Simple and idempotent, but it cannot
  be diffed by state vector, so a sync always sends the whole delete set. On
  the real trace that is 77,463 deletions in 2,639 ranges. Yjs makes
  the same choice.
* **Blocks instead of a balanced tree.** Much simpler, and with a cursor
  cache it is fast for real typing. Worst case (jumping randomly around a
  huge document) is a linear scan over blocks.
* **Two binary formats.** The update format must tolerate any arrival order.
  The snapshot gives that up to load in a single ordered pass and adds a
  checksum, at the cost of being 16% larger on the real trace.
* **Pure Python, standard library only.** Easy to read and to run anywhere;
  pays for it in memory.
* **Relay listens on loopback only.** It has no authentication, so it refuses
  any non-loopback address instead of pretending to be deployable.

## Where it falls short of Yjs and Automerge

* **Memory and object count.** One Python object per character (about 150
  bytes). Yjs stores a typed run as one item and shrinks deleted runs to a
  length; that is most of the gap.
* **No tombstone collection.** Deleted characters keep their node forever.
* **No undo/redo, no cursor or selection tracking, no rich-text formatting,
  no awareness (who is online).** These are large parts of what makes the
  real libraries useful.
* **Arrays hold scalars only.** Nested objects live in maps, not in lists.
* **Indexes are Unicode code points.** A multi-code-point emoji (a family
  emoji, a flag) can be split by two people editing inside it.
* **The pending buffer is simple.** A badly scrambled backlog can cost
  quadratic time. Fine for the sizes tested, not for adversarial ones.
* **No protection against a malicious peer.** Updates are validated for
  shape, but a peer can reuse an ID with different content (replicas will
  then disagree) or send a tiny "one million deleted characters" record that
  makes you allocate a million nodes. There are no signatures and no auth.
* **Replica IDs are 48 random bits.** Collisions are unlikely, not excluded,
  and not detected.
* **Verification is testing, not proof.** The simulator found no failures in
  the runs above; that is evidence, not a theorem. The paper proves the
  algorithm; nothing proves this implementation of it.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | success; all checks passed |
| 1 | a check failed: the simulator found a problem, a planted bug survived, replicas did not converge, or a benchmark stage produced the wrong text |
| 2 | usage or input error (bad flag value, missing or malformed file, no relay to connect to) |
| 130 | interrupted with Ctrl-C |

Expected errors are one plain line on stderr, never a traceback.

## Project layout

```text
mergedoc/
  codec.py        varints, zigzag, tagged scalars; bounds-checked reader
  sequence.py     FugueMax: tree + blocks (Text and Array are built on it)
  types.py        Text, Array, Map (LWW), ORSet, Counter
  doc.py          a replica: log, state vector, pending buffer, save/load
  encoding.py     update format, snapshot format, state vectors
  oracle.py       maximal non-interleaving, checked from the outside
  sim.py          deterministic fault-injection simulator and its checks
  mutants.py      nine planted bugs
  rga.py          textbook RGA baseline (only used for comparison)
  interleave.py   same edits fed to FugueMax / plain Fugue / RGA
  trace.py        parse and safely download the public keystroke trace
  bench.py        replay benchmark: time, memory, sizes
  net.py          framing, asyncio relay, threaded editor client
  editor.py       line-based terminal editor
  demo.py         relay + editor processes, offline and back
  cli.py          argument parsing and exit codes
tests/            253 tests; fixtures/ holds 3,000 real keystrokes of the trace
docs/WALKTHROUGH.md   every file and key function explained, plus interview Q&A
docs/results/     raw output of the runs quoted above
scripts/reproduce.sh
```

## Running tests

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest -q                 # 253 tests, 10-25 s
.venv/bin/pytest -q -m "not tcp"    # skip the ones that open sockets or start processes
.venv/bin/pip-audit && .venv/bin/bandit -r mergedoc -ll
```

The tests never touch the network: the download code is tested with a fake
opener, and socket tests stay on 127.0.0.1. Edge cases covered include empty
documents, a 300,000-character paste, emoji and lone surrogates, CRLF, every
single-byte corruption and truncation of a snapshot, 4,000 randomly corrupted
updates, missing files, folders passed as files, read-only folders, HTTP 429
with `Retry-After`, timeouts, and every invalid CLI value.

## Sources

All opened on 24-25 Dec 2026.

* Matthew Weidner and Martin Kleppmann, *The Art of the Fugue: Minimizing
  Interleaving in Collaborative Text Editing*, 2023.
  <https://arxiv.org/abs/2305.00583> (read via the HTML rendering at
  <https://ar5iv.labs.arxiv.org/html/2305.00583>). Algorithm 1, Definitions
  2, 4 and 6, Lemma 5, Table 1 (which algorithms interleave) and Tables 2-3
  (benchmarks) are what this project follows and quotes.
* Marc Shapiro, Nuno Preguiça, Carlos Baquero and Marek Zawirski, *A
  comprehensive study of Convergent and Commutative Replicated Data Types*,
  INRIA RR-7506, 2011. <https://inria.hal.science/inria-00555588/document>.
  The set follows Specification 15 (op-based OR-Set: element plus unique tag,
  remove deletes the observed pairs). The map is a per-key version of
  Specification 8 (LWW register). The counter differs from the report's
  state-based PN-Counter: it sums exactly-once operations instead. I read the
  text extracted from the PDF, which loses the figures.
* Yjs `INTERNALS.md`.
  <https://raw.githubusercontent.com/yjs/yjs/main/INTERNALS.md>. Source of the
  "numbered inserts + unnumbered delete set + state vector" sync design.
* Kevin Jahns, *crdt-benchmarks* README.
  <https://github.com/dmonad/crdt-benchmarks>. The Yjs and Automerge numbers
  in the comparison table (benchmark B4).
* Martin Kleppmann, *automerge-perf*.
  <https://github.com/automerge/automerge-perf>. The editing trace, pinned at
  commit `da212e98`.

I did not read the original RGA or YATA papers. What this README says about
those algorithms comes from the Fugue paper's survey, and the RGA baseline is
the common textbook formulation, not a transcription of the original.

## Licence and data

Code: MIT, see [LICENSE](LICENSE).

The editing trace is by Martin Kleppmann and is licensed under
[Creative Commons Attribution 4.0](https://creativecommons.org/licenses/by/4.0/).
It is not redistributed in full here. `tests/fixtures/trace-head-3000.js`
contains its first 3,000 edits, cut down for testing, with the attribution
and the changes noted in the file header.
