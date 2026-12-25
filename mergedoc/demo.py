"""``mergedoc demo``: a relay and several editor *processes* on loopback.

The demo starts a relay, launches each editor as a separate Python process,
and drives them through their standard input exactly as a person would type.
Two of the editors are taken offline, everyone edits the same sentence, and
then they reconnect. The run passes only if every process ends up with a
byte-identical document.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time

from .net import RelayThread

NAMES = ("alice", "bob", "carol", "dave", "erin", "frank")
REPLY_TIMEOUT = 20.0


class DemoError(Exception):
    pass


class EditorProcess:
    """One ``mergedoc edit --jsonl`` child process."""

    def __init__(self, name: str, port: int) -> None:
        self.name = name
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mergedoc",
                "edit",
                "--port",
                str(port),
                "--name",
                name,
                "--jsonl",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def send(self, command: str) -> dict:
        try:
            self.proc.stdin.write(command + "\n")
            self.proc.stdin.flush()
            line = self._lines.get(timeout=REPLY_TIMEOUT)
        except (OSError, queue.Empty) as exc:
            raise DemoError(f"editor {self.name} did not answer {command!r}") from exc
        if line is None:
            raise DemoError(f"editor {self.name} exited: {self.proc.stderr.read().strip()}")
        reply = json.loads(line)
        if not reply.get("ok"):
            raise DemoError(f"editor {self.name} rejected {command!r}: {reply.get('error')}")
        return reply

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
                self.proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait(5)
        finally:
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass


def _wait_same(editors, timeout: float = 15.0) -> dict | None:
    """Poll until every editor reports the same digest; return that status."""
    deadline = time.monotonic() + timeout
    while True:
        states = [e.send("status") for e in editors]
        if len({s["digest"] for s in states}) == 1 and not any(s["pending"] for s in states):
            return states[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def run_demo(editors: int = 3, out=None) -> dict:
    out = out or sys.stdout

    def say(text: str = "") -> None:
        print(text, file=out, flush=True)

    relay = RelayThread()
    port = relay.start()
    procs: list[EditorProcess] = []
    result = {"editors": editors, "converged": False, "final_text": None, "port": port}
    try:
        say(f"relay listening on 127.0.0.1:{port}")
        procs = [EditorProcess(NAMES[i], port) for i in range(editors)]
        for p in procs:
            p.send("status")
        say(f"started {editors} editor processes: " + ", ".join(p.name for p in procs))
        first, others = procs[0], procs[1:]

        say()
        say("1. everyone online: alice types a sentence")
        first.send("a The quick fox jumps over the dog.")
        state = _wait_same(procs)
        if state is None:
            raise DemoError("editors did not converge while all were online")
        say(f"   all {editors} editors show: {state['text']!r}")

        say()
        say("2. " + " and ".join(p.name for p in others) + " go offline; everyone keeps editing")
        for p in others:
            p.send("off")
        first.send("i 10 brown ")  # "The quick brown fox ..."
        say(f"   alice (online)   -> {first.send('show')['text']!r}")
        for n, p in enumerate(others):
            if n % 2 == 0:
                p.send("i 10 red ")  # same position as alice's insert
                p.send(f"d {len('The quick red fox jumps over the ')} 3")  # delete "dog"
                p.send(f"i {len('The quick red fox jumps over the ')} lazy cat")
            else:
                p.send("i 0 Look! ")
                p.send("a  Twice.")
            say(f"   {p.name} (offline) -> {p.send('show')['text']!r}")
        digests = {p.send("status")["digest"] for p in procs}
        say(f"   {len(digests)} different versions of the document exist right now")

        say()
        say("3. the offline editors reconnect")
        for p in others:
            p.send("on")
        state = _wait_same(procs)
        if state is None:
            raise DemoError("editors did not converge after reconnecting")
        for p in procs:
            reply = p.send("status")
            say(f"   {p.name:<6} {reply['digest']}  {reply['text']!r}")
        result.update(converged=True, final_text=state["text"], digest=state["digest"])
        result["relay_updates"] = relay.relay.updates_relayed
        say()
        say(f"converged: all {editors} processes hold byte-identical documents")
    finally:
        for p in procs:
            p.close()
        relay.stop()
    return result
