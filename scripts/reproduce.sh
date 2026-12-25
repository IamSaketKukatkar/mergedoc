#!/usr/bin/env bash
# Re-run everything behind the numbers in the README.
# Usage: scripts/reproduce.sh [path/to/editing-trace.js]
# Raw output goes to docs/results/.
set -euo pipefail
cd "$(dirname "$0")/.."

TRACE="${1:-editing-trace.js}"
OUT=docs/results
mkdir -p "$OUT"

if [ ! -f "$TRACE" ]; then
  mergedoc fetch-trace --out "$TRACE"
fi

{ uptime; mergedoc bench --trace "$TRACE" --repeats 5 --out "$OUT/bench.json"; uptime; } | tee "$OUT/bench.txt"
mergedoc sim --seeds 10000 | tee "$OUT/sim.txt"
mergedoc mutants --max-seeds 1000 | tee "$OUT/mutants.txt"
mergedoc interleave --sessions 20000 | tee "$OUT/interleave.txt"
mergedoc demo | tee "$OUT/demo.txt"
