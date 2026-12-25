"""A line-based terminal editor on top of :class:`EditorClient`.

It is deliberately plain: type a command, press Enter. That keeps it working
in any terminal, over a pipe, and on Windows, and it lets the demo drive
several editors as ordinary child processes.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

from .codec import DecodeError
from .doc import Doc
from .net import EditorClient

HELP = """commands:
  show              print the shared text
  i POS TEXT        insert TEXT before position POS (\\n in TEXT means newline)
  a TEXT            append TEXT at the end
  d POS [COUNT]     delete COUNT characters (default 1) starting at POS
  off / on          disconnect from the relay / reconnect
  status            connection state, sizes and a digest of the document
  save PATH         write a snapshot file
  help              this text
  quit              leave (also Ctrl-D)"""


class CommandError(Exception):
    """A command the user typed cannot be carried out."""


def digest(doc: Doc) -> str:
    return hashlib.sha256(doc.save()).hexdigest()[:16]


class Editor:
    def __init__(self, client: EditorClient, name: str, jsonl: bool = False) -> None:
        self.client = client
        self.name = name
        self.jsonl = jsonl
        self.text = client.doc.get_text("text")

    def execute(self, line: str) -> dict | None:
        """Run one command line; returns a result dict, or None for ``quit``."""
        line = line.rstrip("\r\n")
        command, _, rest = line.lstrip().partition(" ")
        command = command.lower()
        client = self.client
        if command in ("quit", "exit", "q"):
            return None
        if command in ("", "show"):
            pass
        elif command == "help":
            return {"ok": True, "message": HELP}
        elif command == "i":
            pos, _, text = rest.partition(" ")
            index = self._number(pos, "POS")
            with client.lock:
                self._range_check(index, 0)
                self.text.insert(index, _unescape(text))
        elif command == "a":
            with client.lock:
                self.text.append(_unescape(rest))
        elif command == "d":
            parts = rest.split()
            if not 1 <= len(parts) <= 2:
                raise CommandError("usage: d POS [COUNT]")
            index = self._number(parts[0], "POS")
            count = self._number(parts[1], "COUNT") if len(parts) == 2 else 1
            with client.lock:
                self._range_check(index, count)
                self.text.delete(index, count)
        elif command == "off":
            client.disconnect()
        elif command == "on":
            try:
                client.connect()
            except OSError as exc:
                raise CommandError(f"cannot reach the relay: {exc}") from exc
        elif command == "status":
            pass
        elif command == "save":
            if not rest.strip():
                raise CommandError("usage: save PATH")
            try:
                with client.lock:
                    size = client.doc.save_file(rest.strip())
            except OSError as exc:
                raise CommandError(f"cannot write {rest.strip()}: {exc.strerror or exc}") from exc
            return {"ok": True, "message": f"saved {size} bytes"}
        else:
            raise CommandError(f"unknown command {command!r} (try: help)")
        with client.lock:
            doc = client.doc
            return {
                "ok": True,
                "name": self.name,
                "online": client.online,
                "text": self.text.to_string(),
                "digest": digest(doc),
                "items": doc.stats()["items"],
                "pending": doc.pending(),
            }

    def _number(self, raw: str, what: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise CommandError(f"{what} must be a whole number") from None
        if value < 0:
            raise CommandError(f"{what} must not be negative")
        return value

    def _range_check(self, index: int, count: int) -> None:
        size = len(self.text)
        if index + count > size:
            raise CommandError(f"position is past the end (the text has {size} characters)")

    def render(self, result: dict) -> str:
        if self.jsonl:
            return json.dumps(result, ensure_ascii=True)
        if "message" in result:
            return result["message"]
        state = "online" if result["online"] else "OFFLINE"
        return f"[{self.name} {state}] {result['text']!r}"

    def run(self, stdin=None, stdout=None) -> int:
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        interactive = not self.jsonl and stdin.isatty()
        if interactive:
            print(HELP, file=stdout)
            self.client.on_remote = lambda: print(
                f"\n  (remote edit) {self.text.to_string()!r}", file=stdout, flush=True
            )
        while True:
            if interactive:
                print(f"{self.name}> ", end="", file=stdout, flush=True)
            line = stdin.readline()
            if not line:
                break
            try:
                result = self.execute(line)
            except CommandError as exc:
                result = {"ok": False, "error": str(exc)}
                print(
                    json.dumps(result) if self.jsonl else f"error: {exc}", file=stdout, flush=True
                )
                continue
            if result is None:
                break
            print(self.render(result), file=stdout, flush=True)
        return 0


def _unescape(text: str) -> str:
    return text.replace("\\n", "\n").replace("\\t", "\t")


def open_editor(port: int, name: str, path: str | None, jsonl: bool, offline: bool) -> Editor:
    """Build an editor, loading ``path`` first if it exists."""
    doc = None
    if path and os.path.exists(path):
        doc = Doc.load_file(path)
    client = EditorClient(port, doc=doc)
    if not offline:
        client.connect()
    return Editor(client, name, jsonl)


__all__ = ["CommandError", "DecodeError", "Editor", "digest", "open_editor"]
