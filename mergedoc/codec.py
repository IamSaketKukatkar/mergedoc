"""Low-level binary reader/writer shared by the update and snapshot formats.

Everything is built from four primitives:

* unsigned LEB128 varints (7 bits per byte, like Protocol Buffers),
* zigzag varints for signed integers,
* length-prefixed byte strings,
* one tagged encoding for the JSON-like scalar values users can store.

The reader never trusts its input: every read is bounds-checked and raises
:class:`DecodeError` instead of an IndexError, so a truncated or hostile
message cannot crash the caller or make it allocate unbounded memory.
"""

from __future__ import annotations

import struct

MAX_VARINT_BYTES = 10  # enough for 64-bit values; longer encodings are rejected
INT_MIN = -(1 << 63)
INT_MAX = (1 << 63) - 1

# Value tags.
V_NULL = 0
V_FALSE = 1
V_TRUE = 2
V_INT = 3
V_FLOAT = 4
V_STR = 5
V_BYTES = 6
V_CONTAINER = 7  # followed by one byte: the container kind
V_DELETED = 8  # a deleted map key

_UTF8_ERRORS = "surrogatepass"  # lone surrogates must survive a round trip


class DecodeError(ValueError):
    """The bytes are not a well-formed mergedoc update or snapshot."""


class Writer:
    """Append-only byte buffer with the encoders used by both formats."""

    __slots__ = ("buf",)

    def __init__(self) -> None:
        self.buf = bytearray()

    def byte(self, value: int) -> None:
        self.buf.append(value)

    def uint(self, value: int) -> None:
        buf = self.buf
        while value > 0x7F:
            buf.append((value & 0x7F) | 0x80)
            value >>= 7
        buf.append(value)

    def sint(self, value: int) -> None:
        self.uint((value << 1) if value >= 0 else ((-value << 1) - 1))

    def raw(self, data: bytes) -> None:
        self.buf += data

    def blob(self, data: bytes) -> None:
        self.uint(len(data))
        self.buf += data

    def text(self, value: str) -> None:
        self.blob(value.encode("utf-8", _UTF8_ERRORS))

    def scalar(self, value: object) -> None:
        """Encode one user-visible scalar (not a container, not DELETED)."""
        if value is None:
            self.buf.append(V_NULL)
        elif value is True:
            self.buf.append(V_TRUE)
        elif value is False:
            self.buf.append(V_FALSE)
        elif isinstance(value, int):
            self.buf.append(V_INT)
            self.sint(value)
        elif isinstance(value, float):
            self.buf.append(V_FLOAT)
            self.buf += struct.pack("<d", value)
        elif isinstance(value, str):
            self.buf.append(V_STR)
            self.text(value)
        elif isinstance(value, (bytes, bytearray)):
            self.buf.append(V_BYTES)
            self.blob(bytes(value))
        else:  # pragma: no cover - callers validate with check_scalar first
            raise TypeError(f"cannot encode value of type {type(value).__name__}")

    def getvalue(self) -> bytes:
        return bytes(self.buf)


class Reader:
    """Bounds-checked cursor over an immutable byte string."""

    __slots__ = ("data", "pos", "end")

    def __init__(self, data: bytes, start: int = 0, end: int | None = None) -> None:
        self.data = data
        self.pos = start
        self.end = len(data) if end is None else end

    def remaining(self) -> int:
        return self.end - self.pos

    def byte(self) -> int:
        if self.pos >= self.end:
            raise DecodeError("unexpected end of data")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def uint(self) -> int:
        data = self.data
        pos = self.pos
        end = self.end
        result = 0
        shift = 0
        while True:
            if pos >= end:
                raise DecodeError("unexpected end of data inside a varint")
            byte = data[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if byte < 0x80:
                break
            shift += 7
            if shift >= 7 * MAX_VARINT_BYTES:
                raise DecodeError("varint is longer than 10 bytes")
        if result > 0xFFFFFFFFFFFFFFFF:
            raise DecodeError("varint does not fit in 64 bits")
        self.pos = pos
        return result

    def sint(self) -> int:
        raw = self.uint()
        return (raw >> 1) if not raw & 1 else -((raw + 1) >> 1)

    def count(self, min_bytes_each: int = 1) -> int:
        """Read a length/count and check the rest of the input could hold it.

        This is what stops a 5-byte message from claiming to contain four
        billion records and making the decoder allocate for them.
        """
        value = self.uint()
        if value * min_bytes_each > self.end - self.pos:
            raise DecodeError("a count is larger than the data that follows it")
        return value

    def raw(self, size: int) -> bytes:
        if size < 0 or size > self.end - self.pos:
            raise DecodeError("unexpected end of data")
        chunk = self.data[self.pos : self.pos + size]
        self.pos += size
        return chunk

    def blob(self) -> bytes:
        return self.raw(self.count())

    def text(self) -> str:
        try:
            return self.blob().decode("utf-8", _UTF8_ERRORS)
        except UnicodeDecodeError as exc:
            raise DecodeError("a string is not valid UTF-8") from exc

    def scalar_after_tag(self, tag: int) -> object:
        if tag == V_NULL:
            return None
        if tag == V_FALSE:
            return False
        if tag == V_TRUE:
            return True
        if tag == V_INT:
            value = self.sint()
            if not INT_MIN <= value <= INT_MAX:
                raise DecodeError("integer does not fit in 64 bits")
            return value
        if tag == V_FLOAT:
            return struct.unpack("<d", self.raw(8))[0]
        if tag == V_STR:
            return self.text()
        if tag == V_BYTES:
            return self.blob()
        raise DecodeError(f"unknown value tag {tag}")

    def scalar(self) -> object:
        return self.scalar_after_tag(self.byte())

    def expect_end(self) -> None:
        if self.pos != self.end:
            raise DecodeError("unexpected extra bytes after the end of the data")


def check_scalar(value: object) -> None:
    """Raise if ``value`` is not something a document can store."""
    if value is None or isinstance(value, (bool, float, str, bytes)):
        return
    if isinstance(value, int):
        if not INT_MIN <= value <= INT_MAX:
            raise ValueError("integers must fit in 64 bits (signed)")
        return
    raise TypeError(
        f"unsupported value type {type(value).__name__}: use None, bool, int, float, str or bytes"
    )
