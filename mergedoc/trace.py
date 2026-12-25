"""The real-world editing trace used for benchmarking.

The trace is every keystroke Martin Kleppmann made while writing the LaTeX
source of a research paper: 182,315 single-character inserts and 77,463
single-character deletes. It is published in the ``automerge-perf``
repository under the Creative Commons Attribution 4.0 licence, as a
JavaScript file that defines two things::

    const edits = [[0, 0, "\\"], [1, 0, "d"], ...];   // [position, deleteCount, inserted?]
    const finalText = "...";

mergedoc does not ship the 4.5 MB file. ``mergedoc fetch-trace`` downloads
it from a pinned commit and checks its SHA-256 before saving it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import __version__

TRACE_COMMIT = "da212e984c777d31ee7d888f82637288aa4c61d3"
TRACE_URL = (
    "https://raw.githubusercontent.com/automerge/automerge-perf/"
    f"{TRACE_COMMIT}/edit-by-index/editing-trace.js"
)
TRACE_SHA256 = "23116070719243e2950c310006dd50b3d80744be7542a86c62e7d5c2ed7326d0"
ALLOWED_HOSTS = frozenset({"raw.githubusercontent.com"})
MAX_TRACE_BYTES = 16 * 1024 * 1024
MAX_ATTEMPTS = 3
USER_AGENT = f"mergedoc/{__version__}"

_FINAL_RE = re.compile(r"const\s+finalText\s*=\s*(\"(?:[^\"\\]|\\.)*\")\s*;?", re.S)


class TraceError(ValueError):
    """The trace file is missing, damaged, or not in the expected format."""


def parse_trace(source: str) -> tuple[list[tuple[int, int, str]], str]:
    """Parse ``editing-trace.js`` text into ``(edits, final_text)``.

    Each edit is ``(position, delete_count, inserted_text)``; inserted_text
    is ``""`` for a pure delete.
    """
    start = source.find("const edits")
    if start < 0:
        raise TraceError("trace file has no 'const edits = [...]' section")
    open_at = source.find("[", start)
    close_at = source.find("];", open_at)
    if open_at < 0 or close_at < 0:
        raise TraceError("the edits array in the trace file is not closed")
    body = source[open_at : close_at + 1]
    body = re.sub(r",\s*\]\s*$", "]", body)  # tolerate a trailing comma
    try:
        raw = json.loads(body)
    except json.JSONDecodeError as exc:
        raise TraceError(f"the edits array is not valid JSON ({exc.msg})") from exc
    edits = []
    for n, item in enumerate(raw):
        ok = (
            isinstance(item, list)
            and len(item) in (2, 3)
            and type(item[0]) is int
            and type(item[1]) is int
            and item[0] >= 0
            and item[1] >= 0
            and (len(item) == 2 or isinstance(item[2], str))
        )
        if not ok:
            raise TraceError(f"edit number {n} is not [position, deleteCount, text]")
        edits.append((item[0], item[1], item[2] if len(item) == 3 else ""))
    match = _FINAL_RE.search(source, close_at)
    if not match:
        raise TraceError("trace file has no 'const finalText = \"...\"' line")
    try:
        final_text = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise TraceError("finalText is not a valid string literal") from exc
    return edits, final_text


def load_trace(path: str) -> tuple[list[tuple[int, int, str]], str]:
    if os.path.isdir(path):
        raise TraceError(f"{path} is a folder, not a trace file")
    if os.path.getsize(path) > MAX_TRACE_BYTES:
        raise TraceError(f"{path} is larger than {MAX_TRACE_BYTES} bytes")
    with open(path, encoding="utf-8", newline="") as handle:
        return parse_trace(handle.read())


def replay(text, edits) -> None:
    """Apply index-based edits to a :class:`mergedoc.Text`."""
    insert = text.insert
    delete = text.delete
    for position, removed, inserted in edits:
        if removed:
            delete(position, removed)
        if inserted:
            insert(position, inserted)


def fetch_trace(dest: str, timeout: float = 30.0, url: str = TRACE_URL, opener=None) -> int:
    """Download the trace, verify its checksum, write it to ``dest``.

    Returns the number of bytes written. ``opener`` exists so tests can
    replace the network.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise TraceError("refusing to download from a host that is not on the allowlist")
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    data = b""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with opener(request, timeout=timeout) as response:
                data = response.read(MAX_TRACE_BYTES + 1)
            break
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt == MAX_ATTEMPTS:
                raise TraceError(f"download failed: HTTP {exc.code}") from exc
            time.sleep(_retry_delay(exc.headers.get("Retry-After"), attempt))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == MAX_ATTEMPTS:
                reason = getattr(exc, "reason", exc)
                raise TraceError(f"download failed: {reason}") from exc
            time.sleep(_retry_delay(None, attempt))
    if len(data) > MAX_TRACE_BYTES:
        raise TraceError("download is larger than expected; refusing to keep it")
    digest = hashlib.sha256(data).hexdigest()
    if digest != TRACE_SHA256:
        raise TraceError("downloaded file does not match the pinned SHA-256; not saving it")
    tmp = f"{dest}.tmp-{os.getpid()}"
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return len(data)


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    """Seconds to wait: the server's Retry-After if sane, else 1s, 2s, 4s."""
    if retry_after:
        try:
            return min(30.0, max(0.0, float(retry_after)))
        except ValueError:
            pass
    return float(2 ** (attempt - 1))
