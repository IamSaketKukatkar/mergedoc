"""A tiny sync protocol over TCP: a relay and an editor client.

Wire format: every message is ``4-byte big-endian length | 1-byte type |
payload``. There are only two message types:

* ``SV``  - "here is my state vector" (sent by both sides right after
  connecting). The receiver answers with an UPDATE holding whatever the
  sender is missing.
* ``UPDATE`` - a mergedoc update. The relay merges it into its own copy of
  the document and forwards the same bytes to every other client.

Because the relay keeps a full replica, a client that was offline catches up
from the relay even if the peers that made the edits have left. And because
updates are idempotent and order-free, nobody has to track who has seen what.

The relay has no authentication, so it only ever listens on loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
import struct
import threading
import time

from .codec import DecodeError
from .doc import Doc, UpdateError

MSG_SV = 1
MSG_UPDATE = 2
MAX_FRAME = 16 * 1024 * 1024
MAX_BACKLOG = 4 * MAX_FRAME  # a client this far behind on reading is disconnected
SAVE_INTERVAL = 1.0  # the relay writes its file at most this often (seconds)
_HEADER = struct.Struct(">IB")


class ProtocolError(Exception):
    """The other side sent something that is not a valid frame."""


def frame(kind: int, payload: bytes) -> bytes:
    if len(payload) + 1 > MAX_FRAME:
        raise ProtocolError("message is larger than the 16 MiB frame limit")
    return _HEADER.pack(len(payload) + 1, kind) + payload


def check_loopback(host: str) -> str:
    """Return ``host`` if it is a loopback address, else raise ValueError."""
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"{host!r} is not an IP address") from exc
    if not address.is_loopback:
        raise ValueError("the relay has no authentication, so only loopback addresses are allowed")
    return host


# ---------------------------------------------------------------- relay


class Relay:
    """Asyncio TCP relay that also holds a replica of the document."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, path: str | None = None) -> None:
        self.host = check_loopback(host)
        self.port = port
        self.path = path
        self.doc = Doc.load_file(path) if path and os.path.exists(path) else Doc()
        self.clients: set[asyncio.StreamWriter] = set()
        self.updates_relayed = 0
        self._server: asyncio.AbstractServer | None = None
        self._dirty = False
        self._last_save = 0.0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for writer in list(self.clients):
            writer.close()
        self.save(force=True)

    def save(self, force: bool = False) -> None:
        if not (self.path and self._dirty):
            return
        now = time.monotonic()
        if force or now - self._last_save >= SAVE_INTERVAL:
            self.doc.save_file(self.path)
            self._dirty = False
            self._last_save = now

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        try:
            writer.write(frame(MSG_SV, self.doc.encode_state_vector()))
            await writer.drain()
            while True:
                header = await reader.readexactly(_HEADER.size)
                size, kind = _HEADER.unpack(header)
                if not 1 <= size <= MAX_FRAME:
                    raise ProtocolError("bad frame length")
                payload = await reader.readexactly(size - 1)
                if kind == MSG_SV:
                    writer.write(frame(MSG_UPDATE, self.doc.encode_update(payload)))
                    await writer.drain()
                elif kind == MSG_UPDATE:
                    self.doc.apply_update(payload)
                    self._dirty = True
                    self.updates_relayed += 1
                    message = header + payload
                    for other in list(self.clients):
                        if other is writer:
                            continue
                        if other.transport.get_write_buffer_size() > MAX_BACKLOG:
                            other.close()  # not reading; it will resync when it reconnects
                        else:
                            other.write(message)
                    self.save()
                else:
                    raise ProtocolError("unknown message type")
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass  # the client went away; nothing to clean up beyond the socket
        except (ProtocolError, DecodeError, UpdateError):
            pass  # a client that sends garbage is simply dropped
        finally:
            self.clients.discard(writer)
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()


class RelayThread:
    """Run a :class:`Relay` on a background thread (used by tests and the demo)."""

    def __init__(self, port: int = 0, path: str | None = None) -> None:
        self.relay = Relay("127.0.0.1", port, path)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mergedoc-relay", daemon=True)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self.relay.start())
        self._ready.set()
        self._loop.run_forever()

    def start(self) -> int:
        self._thread.start()
        if not self._ready.wait(10):
            raise RuntimeError("relay did not start")
        return self.relay.port

    def stop(self) -> None:
        future = asyncio.run_coroutine_threadsafe(self.relay.close(), self._loop)
        with contextlib.suppress(Exception):
            future.result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        if not self._loop.is_running():
            self._loop.close()


# --------------------------------------------------------------- client


class EditorClient:
    """A document plus a connection to the relay that can drop and come back."""

    def __init__(self, port: int, host: str = "127.0.0.1", doc: Doc | None = None) -> None:
        self.host = check_loopback(host)
        self.port = port
        self.doc = doc or Doc()
        self.lock = threading.RLock()  # guards the doc and the socket
        self.on_remote = None  # optional callback after a remote update is applied
        self._sock: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self.doc.on_update(self._send_update)

    @property
    def online(self) -> bool:
        return self._sock is not None

    def connect(self, timeout: float = 5.0) -> None:
        """Connect and start syncing. Raises OSError if the relay is not there."""
        with self.lock:
            if self._sock is not None:
                return
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
            sock.sendall(frame(MSG_SV, self.doc.encode_state_vector()))
        self._reader = threading.Thread(target=self._read_loop, args=(sock,), daemon=True)
        self._reader.start()

    def disconnect(self) -> None:
        with self.lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        reader = self._reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(2)

    def _send_update(self, data: bytes) -> None:
        # Called with the lock held (edits are made under it). While offline
        # the edit simply stays local; the state-vector exchange on reconnect
        # delivers it later.
        sock = self._sock
        if sock is None:
            return
        try:
            sock.sendall(frame(MSG_UPDATE, data))
        except OSError:
            self._drop(sock)

    def _drop(self, sock: socket.socket) -> None:
        with self.lock:
            if self._sock is sock:
                self._sock = None
        with contextlib.suppress(OSError):
            sock.close()

    def _read_loop(self, sock: socket.socket) -> None:
        try:
            while True:
                size, kind = _HEADER.unpack(_recv_exactly(sock, _HEADER.size))
                if not 1 <= size <= MAX_FRAME:
                    raise ProtocolError("bad frame length")
                payload = _recv_exactly(sock, size - 1)
                with self.lock:
                    if self._sock is not sock:
                        return
                    if kind == MSG_SV:
                        sock.sendall(frame(MSG_UPDATE, self.doc.encode_update(payload)))
                    elif kind == MSG_UPDATE:
                        self.doc.apply_update(payload)
                    else:
                        raise ProtocolError("unknown message type")
                if kind == MSG_UPDATE and self.on_remote is not None:
                    self.on_remote()
        except (OSError, EOFError, ProtocolError, DecodeError, UpdateError):
            self._drop(sock)

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        """Poll ``predicate()`` (called under the lock) until true or timeout."""
        deadline = time.monotonic() + timeout
        while True:
            with self.lock:
                if predicate():
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def _recv_exactly(sock: socket.socket, size: int) -> bytes:
    chunks = []
    while size:
        chunk = sock.recv(min(size, 1 << 16))
        if not chunk:
            raise EOFError("connection closed")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)
