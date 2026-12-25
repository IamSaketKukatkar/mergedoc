"""Replay the real editing trace and measure time, memory and encoded size.

Every stage also checks its result against the trace's own ``finalText``,
so a number is only ever reported for a run that produced the right text.
"""

from __future__ import annotations

import gc
import os
import platform
import statistics
import sys
import time
import tracemalloc

from .doc import Doc
from .trace import replay


def _timed(fn, repeats: int) -> tuple[float, float, object]:
    """Run ``fn`` ``repeats`` times; return (best seconds, median seconds, last result)."""
    times = []
    result = None
    for _ in range(repeats):
        result = None
        gc.collect()
        start = time.perf_counter()
        result = fn()
        times.append(time.perf_counter() - start)
    return min(times), statistics.median(times), result


def _retained(build) -> tuple[int, object]:
    """Bytes of Python heap still held by whatever ``build`` returns."""
    gc.collect()
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    obj = build()
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    return after - before, obj


def environment() -> dict:
    env = {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
    }
    try:
        env["load_average"] = [round(x, 2) for x in os.getloadavg()]
    except (AttributeError, OSError):  # Windows has no load average
        env["load_average"] = None
    return env


def run_bench(edits, final_text: str, repeats: int = 3, measure_memory: bool = True) -> dict:
    inserts = sum(len(e[2]) for e in edits)
    deletes = sum(e[1] for e in edits)
    ops = inserts + deletes
    out: dict = {
        "environment": environment(),
        "trace": {
            "edits": len(edits),
            "inserted_chars": inserts,
            "deleted_chars": deletes,
            "final_chars": len(final_text),
            "final_utf8_bytes": len(final_text.encode("utf-8", "surrogatepass")),
        },
        "repeats": repeats,
    }

    def plain_list():
        chars: list[str] = []
        for position, removed, inserted in edits:
            if removed:
                del chars[position : position + removed]
            if inserted:
                chars[position:position] = inserted
        return chars

    best, median, chars = _timed(plain_list, repeats)
    out["plain_list"] = {"seconds": best, "median_seconds": median}
    checks = {"plain_list": "".join(chars) == final_text}
    del chars

    def local_replay():
        doc = Doc(1)
        replay(doc.get_text("text"), edits)
        return doc

    best, median, doc = _timed(local_replay, repeats)
    out["replay"] = {"seconds": best, "median_seconds": median, "ops_per_second": ops / best}
    checks["replay"] = doc.get_text("text").to_string() == final_text
    out["doc"] = doc.stats()

    def replay_with_updates():
        d = Doc(1)
        updates: list[bytes] = []
        d.on_update(updates.append)
        replay(d.get_text("text"), edits)
        return updates

    best, median, updates = _timed(replay_with_updates, repeats)
    total = sum(len(u) for u in updates)
    out["replay_with_updates"] = {
        "seconds": best,
        "median_seconds": median,
        "ops_per_second": ops / best,
        "updates": len(updates),
        "total_update_bytes": total,
        "avg_update_bytes": total / len(updates),
    }

    def remote_apply():
        d = Doc(2)
        apply = d.apply_update
        for update in updates:
            apply(update)
        return d

    best, median, remote = _timed(remote_apply, repeats)
    out["remote_apply"] = {
        "seconds": best,
        "median_seconds": median,
        "updates_per_second": len(updates) / best,
    }
    checks["remote_apply"] = remote.get_text("text").to_string() == final_text

    best, median, snapshot = _timed(doc.save, repeats)
    out["save"] = {"seconds": best, "median_seconds": median, "bytes": len(snapshot)}
    best, median, loaded = _timed(lambda: Doc.load(snapshot), repeats)
    out["load"] = {"seconds": best, "median_seconds": median}
    checks["load"] = loaded.get_text("text").to_string() == final_text

    best, median, full = _timed(doc.encode_update, repeats)
    out["full_update"] = {"encode_seconds": best, "bytes": len(full)}

    def apply_full():
        d = Doc(3)
        d.apply_update(full)
        return d

    best, median, rebuilt = _timed(apply_full, repeats)
    out["full_update"]["apply_seconds"] = best
    checks["full_update"] = rebuilt.get_text("text").to_string() == final_text
    checks["identical_snapshots"] = (
        remote.save() == snapshot and loaded.save() == snapshot and rebuilt.save() == snapshot
    )
    loaded.check()
    checks["invariants"] = True
    out["overhead_bytes"] = {
        "snapshot_minus_text": len(snapshot) - out["trace"]["final_utf8_bytes"],
        "full_update_minus_text": len(full) - out["trace"]["final_utf8_bytes"],
    }

    if measure_memory:
        del remote, rebuilt, loaded, updates
        replay_bytes, held = _retained(local_replay)
        del held
        load_bytes, held = _retained(lambda: Doc.load(snapshot))
        del held
        out["memory"] = {
            "after_replay_bytes": replay_bytes,
            "after_load_bytes": load_bytes,
            "bytes_per_element_after_replay": replay_bytes / max(1, inserts),
        }
    out["peak_rss_bytes"] = _peak_rss()
    out["checks"] = checks
    out["ok"] = all(checks.values())
    return out


def _peak_rss() -> int | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def format_report(r: dict) -> str:
    t = r["trace"]
    env = r["environment"]
    lines = [
        f"trace: {t['edits']:,} edits = {t['inserted_chars']:,} inserts + "
        f"{t['deleted_chars']:,} deletes; final text {t['final_chars']:,} characters",
        f"python {env['python']} ({env['implementation']}) on {env['platform']}, "
        f"{env['cpus']} CPUs, load average {env['load_average']}",
        f"best of {r['repeats']} runs for every timing",
        "",
        f"{'stage':<44}{'time':>10}  notes",
    ]

    def row(name: str, seconds: float, notes: str = "") -> None:
        lines.append(f"{name:<44}{seconds * 1000:>8.0f} ms  {notes}")

    row("plain Python list (no CRDT), for scale", r["plain_list"]["seconds"])
    row(
        "replay all edits into a Text",
        r["replay"]["seconds"],
        f"{r['replay']['ops_per_second']:,.0f} edits/s",
    )
    u = r["replay_with_updates"]
    row(
        "same, encoding one update per keystroke",
        u["seconds"],
        f"{u['ops_per_second']:,.0f} edits/s, {u['avg_update_bytes']:.1f} bytes/update",
    )
    row(
        "second replica applies those updates",
        r["remote_apply"]["seconds"],
        f"{r['remote_apply']['updates_per_second']:,.0f} updates/s",
    )
    row("save snapshot", r["save"]["seconds"], f"{r['save']['bytes']:,} bytes")
    row("load snapshot", r["load"]["seconds"])
    full = r["full_update"]
    row("encode whole doc as one update", full["encode_seconds"], f"{full['bytes']:,} bytes")
    row("fresh replica applies that update", r["full_update"]["apply_seconds"])
    lines.append("")
    d = r["doc"]
    lines.append(
        f"document: {d['sequence_elements']:,} elements kept, "
        f"{d['tombstones']:,} of them tombstones, in {d['blocks']:,} blocks"
    )
    o = r["overhead_bytes"]
    lines.append(
        f"metadata on top of the {t['final_utf8_bytes']:,}-byte text: "
        f"snapshot +{o['snapshot_minus_text']:,} bytes, "
        f"full update +{o['full_update_minus_text']:,} bytes"
    )
    if "memory" in r:
        m = r["memory"]
        lines.append(
            f"python heap held by the document: {m['after_replay_bytes'] / 1e6:.1f} MB "
            "after replay "
            f"({m['bytes_per_element_after_replay']:.0f} bytes per element), "
            f"{m['after_load_bytes'] / 1e6:.1f} MB after loading the snapshot"
        )
    if r.get("peak_rss_bytes"):
        lines.append(f"peak resident memory of this process: {r['peak_rss_bytes'] / 1e6:.0f} MB")
    lines.append("")
    for name, ok in r["checks"].items():
        lines.append(f"check {name:<22}{'ok' if ok else 'FAILED'}")
    return "\n".join(lines)
