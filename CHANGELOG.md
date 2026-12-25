# Changelog

## 0.1.0 - 2026-12-25

First release.

- `Text` and `Array`: FugueMax sequence CRDT (tree for ordering, blocks for
  fast index lookup).
- `Map` (last-writer-wins), `ORSet` (observed-remove, add wins), `Counter`;
  maps can hold nested texts, arrays, maps, sets and counters.
- State vectors, delta sync, idempotent order-free updates with a buffer for
  items and deletions that arrive early.
- Compact binary update format and a document-order snapshot format with a
  CRC-32; deleted text is never written to either.
- Deterministic simulator with message loss, duplication, delay, partitions,
  repair syncs and save/load cycles; checks convergence, intention
  preservation (including maximal non-interleaving) and type semantics.
- Nine planted bugs the simulator must catch (`mergedoc mutants`).
- Interleaving comparison against a textbook RGA (`mergedoc interleave`).
- Benchmark on the public automerge-perf editing trace (`mergedoc bench`).
- Loopback relay, line-based terminal editor and a multi-process demo.
