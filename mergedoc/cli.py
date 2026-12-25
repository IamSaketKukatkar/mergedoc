"""Command-line interface.

Exit codes: 0 success, 1 a check failed (simulator found a problem, a planted
bug survived, replicas did not converge, a benchmark check failed),
2 usage or input error, 130 interrupted with Ctrl-C.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

from . import __version__
from .codec import DecodeError
from .doc import Doc

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130


class UsageError(Exception):
    """Bad arguments or unusable input; reported as one line, exit code 2."""


def _positive(name: str, minimum: int = 1, maximum: int | None = None):
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be a whole number") from None
        if value < minimum or (maximum is not None and value > maximum):
            limit = f"between {minimum} and {maximum}" if maximum else f"at least {minimum}"
            raise argparse.ArgumentTypeError(f"{name} must be {limit}")
        return value

    return parse


def _port(raw: str) -> int:
    return _positive("port", 0, 65535)(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mergedoc",
        description="CRDTs for collaborative editing, with a simulator that tries to break them.",
    )
    parser.add_argument("--version", action="version", version=f"mergedoc {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("sim", help="run random fault-injection stories and check every guarantee")
    p.add_argument("--seeds", type=_positive("--seeds"), default=200, help="stories per profile")
    p.add_argument("--first-seed", type=_positive("--first-seed", 0), default=0)
    p.add_argument("--profile", choices=["lossy", "reorder", "both"], default="both")
    p.add_argument("--replicas", type=_positive("--replicas", 2, 8), default=None)
    p.add_argument("--steps", type=_positive("--steps", 1, 100_000), default=None)
    p.add_argument("--bug", default=None, metavar="NAME", help="run with one planted bug active")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")

    p = sub.add_parser("mutants", help="plant each known bug and check the simulator catches it")
    p.add_argument("--max-seeds", type=_positive("--max-seeds"), default=1000)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("interleave", help="compare interleaving of FugueMax, plain Fugue and RGA")
    p.add_argument("--sessions", type=_positive("--sessions"), default=2000)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("fetch-trace", help="download the public editing trace (4.5 MB)")
    p.add_argument("--out", default="editing-trace.js", help="where to save it")
    p.add_argument("--timeout", type=_positive("--timeout", 1, 600), default=30)

    p = sub.add_parser("bench", help="replay the editing trace and measure time, memory and size")
    p.add_argument("--trace", required=True, help="path to editing-trace.js")
    p.add_argument("--repeats", type=_positive("--repeats", 1, 100), default=3)
    p.add_argument("--no-memory", action="store_true", help="skip the (slow) memory measurement")
    p.add_argument("--json", action="store_true")
    p.add_argument("--out", default=None, help="also write the JSON result here ('-' for stdout)")

    p = sub.add_parser("relay", help="run the sync relay on loopback")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=_port, default=7373)
    p.add_argument("--file", default=None, help="load this snapshot at start, keep it updated")

    p = sub.add_parser("edit", help="open a terminal editor connected to a relay")
    p.add_argument("--port", type=_port, default=7373)
    p.add_argument("--name", default="me")
    p.add_argument("--file", default=None, help="load this snapshot at start, save it on exit")
    p.add_argument("--offline", action="store_true", help="start disconnected")
    p.add_argument("--jsonl", action="store_true", help="one JSON object per reply (for scripts)")

    p = sub.add_parser("demo", help="relay + several editor processes: go offline, edit, converge")
    p.add_argument("--editors", type=_positive("--editors", 2, 6), default=3)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("inspect", help="show what is inside a snapshot file")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    return parser


# ------------------------------------------------------------------ commands


def cmd_sim(args) -> int:
    from . import mutants
    from .sim import PROFILES, SimConfig, run_many

    patch = None
    if args.bug:
        try:
            patch = mutants.find(args.bug).patch
        except KeyError:
            names = ", ".join(m.name for m in mutants.MUTANTS)
            raise UsageError(f"unknown bug {args.bug!r}; choose one of: {names}") from None
    names = list(PROFILES) if args.profile == "both" else [args.profile]
    report = {"profiles": {}, "failed": 0, "bug": args.bug}
    started = time.perf_counter()
    for name in names:
        base = PROFILES[name]
        config = SimConfig(**{**base.__dict__})
        if args.replicas:
            config.replicas = args.replicas
        if args.steps:
            config.steps = args.steps
        if patch:
            with patch():
                failed, totals = run_many(args.seeds, config, args.first_seed)
        else:
            failed, totals = run_many(args.seeds, config, args.first_seed)
        totals["failures"] = [
            {"seed": r.seed, "check": r.failures[0].check, "detail": str(r.failures[0])}
            for r in failed[:10]
        ]
        report["profiles"][name] = totals
        report["failed"] += totals["failed"]
    report["seconds"] = round(time.perf_counter() - started, 2)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for name, t in report["profiles"].items():
            print(
                f"{name:<8} {t['seeds']} stories, {t['edits']:,} edits, "
                f"{t['delivered']:,} messages delivered ({t['duplicated']:,} duplicates), "
                f"{t['dropped']:,} lost, {t['partitions']:,} partitions, {t['syncs']:,} syncs, "
                f"{t['reloads']:,} save/load cycles -> {t['failed']} failed"
            )
            for failure in t["failures"]:
                print(f"    seed {failure['seed']}: {failure['detail']}")
        verdict = "all checks passed" if not report["failed"] else "CHECKS FAILED"
        print(f"{verdict} in {report['seconds']} s" + (f" (bug: {args.bug})" if args.bug else ""))
    return EXIT_FAILED if report["failed"] else EXIT_OK


def cmd_mutants(args) -> int:
    from .mutants import MUTANTS, hunt

    rows = [hunt(m, args.max_seeds) for m in MUTANTS]
    survivors = [r for r in rows if not r["caught"]]
    if args.json:
        print(json.dumps({"mutants": rows, "survivors": len(survivors)}, indent=2))
    else:
        print(f"{'planted bug':<22}{'caught':<8}{'after':<10}{'by check':<24}what the bug is")
        for r in rows:
            after = f"{r['runs']} run" + ("" if r["runs"] == 1 else "s")
            caught = "yes" if r["caught"] else "NO"
            print(f"{r['mutant']:<22}{caught:<8}{after:<10}{r['check'] or '-':<24}{r['bug']}")
        print(f"{len(rows) - len(survivors)} of {len(rows)} planted bugs caught")
    return EXIT_FAILED if survivors else EXIT_OK


def cmd_interleave(args) -> int:
    from .interleave import FugueMaxList, run_trials, shopping_list_demo
    from .mutants import find
    from .rga import RgaList

    demo = {"fuguemax": shopping_list_demo(FugueMaxList), "rga": shopping_list_demo(RgaList)}
    trials = {"fuguemax": run_trials(FugueMaxList, args.sessions)}
    with find("plain-fugue-order").patch():
        trials["plain-fugue"] = run_trials(FugueMaxList, args.sessions)
    trials["rga"] = run_trials(RgaList, args.sessions, check_ids=False)
    if args.json:
        print(json.dumps({"shopping_list": demo, "trials": trials}, indent=2))
    else:
        print("Two people each add three items to the top of a shared list while offline:")
        print(f"  FugueMax (mergedoc): {demo['fuguemax']}")
        print(f"  textbook RGA:        {demo['rga']}")
        print()
        print(
            f"{args.sessions} random sessions of concurrent typing, sessions that break each rule:"
        )
        print(f"  {'algorithm':<22}{'diverged':>9}{'forward':>9}{'backward':>10}{'tie-break':>11}")
        for name, t in trials.items():
            print(
                f"  {name:<22}{t['diverged']:>9}{t['forward']:>9}{t['backward']:>10}"
                f"{t['tie-break'] if name != 'rga' else 'n/a':>11}"
            )
    clean = trials["fuguemax"]
    bad = clean["diverged"] + clean["forward"] + clean["backward"] + clean["tie-break"]
    return EXIT_FAILED if bad else EXIT_OK


def cmd_fetch_trace(args) -> int:
    from .trace import TRACE_URL, TraceError, fetch_trace

    if os.path.isdir(args.out):
        raise UsageError(f"{args.out} is a folder; give a file name")
    try:
        size = fetch_trace(args.out, timeout=args.timeout)
    except TraceError as exc:
        raise UsageError(str(exc)) from exc
    except OSError as exc:
        raise UsageError(f"cannot write {args.out}: {exc.strerror or exc}") from exc
    print(f"saved {size:,} bytes to {args.out} (SHA-256 verified)")
    print(f"source: {TRACE_URL}")
    print("licence: CC BY 4.0, by Martin Kleppmann (automerge-perf)")
    return EXIT_OK


def cmd_bench(args) -> int:
    from .bench import format_report, run_bench
    from .trace import TraceError, load_trace

    try:
        edits, final_text = load_trace(args.trace)
    except FileNotFoundError:
        raise UsageError(
            f"trace file not found: {args.trace} (get it with: mergedoc fetch-trace)"
        ) from None
    except (TraceError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot use {args.trace}: {exc}") from exc
    except OSError as exc:
        raise UsageError(f"cannot read {args.trace}: {exc.strerror or exc}") from exc
    if not edits:
        raise UsageError(f"{args.trace} contains no edits")
    try:
        result = run_bench(edits, final_text, args.repeats, not args.no_memory)
    except IndexError:
        raise UsageError(f"{args.trace} has an edit outside the text it applies to") from None
    payload = json.dumps(result, indent=2)
    if args.out == "-":
        print(payload)
    else:
        if args.out:
            _write_text(args.out, payload + "\n")
        print(payload if args.json else format_report(result))
    return EXIT_OK if result["ok"] else EXIT_FAILED


def _write_text(path: str, text: str) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except OSError as exc:
        raise UsageError(f"cannot write {path}: {exc.strerror or exc}") from exc
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def cmd_relay(args) -> int:
    from .net import Relay

    try:
        relay = Relay(args.host, args.port, args.file)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc

    async def serve() -> None:
        try:
            await relay.start()
        except OSError as exc:
            raise UsageError(f"cannot listen on {args.host}:{args.port}: {exc.strerror}") from exc
        print(f"relay listening on {relay.host}:{relay.port} (Ctrl-C to stop)", flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            await relay.close()

    asyncio.run(serve())
    return EXIT_OK


def cmd_edit(args) -> int:
    from .editor import open_editor

    if not sys.stdin.isatty():
        # Piped input: do not let a legacy Windows code page garble the text.
        reconfigure = getattr(sys.stdin, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    try:
        editor = open_editor(args.port, args.name, args.file, args.jsonl, args.offline)
    except DecodeError:
        raise
    except OSError as exc:
        if args.file and not isinstance(exc, ConnectionError | TimeoutError):
            raise
        raise UsageError(
            f"no relay is listening on 127.0.0.1:{args.port} "
            "(start one with: mergedoc relay, or use --offline)"
        ) from None
    try:
        code = editor.run()
    finally:
        editor.client.disconnect()
        if args.file:
            editor.client.doc.save_file(args.file)
    return code


def cmd_demo(args) -> int:
    from .demo import DemoError, run_demo

    try:
        result = run_demo(args.editors, out=sys.stderr if args.json else sys.stdout)
    except DemoError as exc:
        print(f"mergedoc: demo failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    if args.json:
        print(json.dumps(result, indent=2))
    return EXIT_OK if result["converged"] else EXIT_FAILED


def cmd_inspect(args) -> int:
    doc = Doc.load_file(args.file)
    info = {
        "file": args.file,
        "bytes": os.path.getsize(args.file),
        "stats": doc.stats(),
        "state_vector": {str(k): v for k, v in sorted(doc.state_vector().items())},
        "content": doc.to_json(),
    }
    if args.json:
        print(json.dumps(info, indent=2, default=_jsonable))
        return EXIT_OK
    s = info["stats"]
    print(f"{args.file}: {info['bytes']:,} bytes")
    print(
        f"{s['items']:,} items from {s['replicas']} replica(s); "
        f"{s['sequence_elements']:,} sequence elements ({s['tombstones']:,} deleted); "
        f"{s['containers']} container(s)"
    )
    for name, value in info["content"].items():
        shown = json.dumps(value, default=_jsonable, ensure_ascii=False)
        if len(shown) > 200:
            shown = shown[:200] + f"... ({len(shown):,} characters)"
        print(f"  {name}: {shown}")
    return EXIT_OK


def _jsonable(value):
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    raise TypeError(f"cannot serialise {type(value).__name__}")


COMMANDS = {
    "sim": cmd_sim,
    "mutants": cmd_mutants,
    "interleave": cmd_interleave,
    "fetch-trace": cmd_fetch_trace,
    "bench": cmd_bench,
    "relay": cmd_relay,
    "edit": cmd_edit,
    "demo": cmd_demo,
    "inspect": cmd_inspect,
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Windows consoles default to a legacy code page; the text we print
        # (document content) can be any Unicode.
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (ValueError, OSError):
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return EXIT_USAGE
    try:
        return COMMANDS[args.command](args)
    except UsageError as exc:
        print(f"mergedoc: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("mergedoc: interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        return EXIT_OK
    except FileNotFoundError as exc:
        print(f"mergedoc: file not found: {exc.filename}", file=sys.stderr)
        return EXIT_USAGE
    except IsADirectoryError as exc:
        print(f"mergedoc: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except PermissionError as exc:
        print(f"mergedoc: permission denied: {exc.filename}", file=sys.stderr)
        return EXIT_USAGE
    except DecodeError as exc:
        print(f"mergedoc: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(f"mergedoc: {exc.strerror or exc}", file=sys.stderr)
        return EXIT_USAGE
