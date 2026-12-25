import hashlib
import io
import urllib.error

import pytest

from mergedoc import Doc, trace
from mergedoc.bench import format_report, run_bench
from mergedoc.trace import TraceError, fetch_trace, load_trace, parse_trace, replay

SMALL = """const edits = [
  [0, 0, "h"],
  [1, 0, "i"],
  [0, 1],
  [0, 0, "\\\\"],
  [0, 0]
];
const finalText = "\\\\i";
if (typeof module === 'object') module.exports = { edits, finalText }
"""


def test_parse_small_synthetic_trace():
    edits, final = parse_trace(SMALL)
    assert edits == [(0, 0, "h"), (1, 0, "i"), (0, 1, ""), (0, 0, "\\"), (0, 0, "")]
    assert final == "\\i"
    t = Doc(1).get_text()
    replay(t, edits)
    assert str(t) == final


def test_parse_tolerates_crlf_line_endings_and_trailing_comma():
    source = SMALL.replace("\n", "\r\n").replace("[0, 0]\r\n]", "[0, 0],\r\n]")
    assert parse_trace(source) == parse_trace(SMALL)


def test_real_trace_fixture_replays_to_its_recorded_text(trace_path):
    """3,000 real keystrokes (see the header of the fixture for its source)."""
    edits, final = load_trace(trace_path)
    assert len(edits) == 3000
    assert sum(1 for e in edits if e[1]) == 576
    doc = Doc(1)
    replay(doc.get_text(), edits)
    assert str(doc.get_text()) == final
    assert final.startswith("\\documentclass")
    doc.check()


def test_real_keystrokes_delivered_in_random_order_still_converge(trace_path):
    """Every keystroke is its own update; the receiver gets them shuffled, some twice."""
    import random

    edits, final = load_trace(trace_path)
    author = Doc(1)
    updates = []
    author.on_update(updates.append)
    replay(author.get_text(), edits)
    rng = random.Random(7)
    shuffled = updates + rng.sample(updates, 500)
    rng.shuffle(shuffled)
    reader = Doc(2)
    for update in shuffled:
        reader.apply_update(update)
    assert reader.pending() == 0
    assert str(reader.get_text()) == final
    assert reader.save() == author.save()
    reader.check()


@pytest.mark.parametrize(
    "source, message",
    [
        ("", "no 'const edits"),
        ("const edits = [[0, 0, 'x']", "not closed"),
        ('const edits = [[0, 0, x]];\nconst finalText = "";', "not valid JSON"),
        ('const edits = [[0, "0", "x"]];\nconst finalText = "";', "edit number 0"),
        ('const edits = [[-1, 0, "x"]];\nconst finalText = "";', "edit number 0"),
        ('const edits = [[0, 0, "x"], [1]];\nconst finalText = "";', "edit number 1"),
        ('const edits = [[0, 0, "x"]];\n', "no 'const finalText"),
    ],
)
def test_malformed_trace_files(source, message):
    with pytest.raises(TraceError, match=message):
        parse_trace(source)


def test_load_trace_file_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_trace(str(tmp_path / "missing.js"))
    with pytest.raises(TraceError, match="folder"):
        load_trace(str(tmp_path))
    binary = tmp_path / "binary.js"
    binary.write_bytes(b"\xff\xfe\x00garbage")
    with pytest.raises(UnicodeDecodeError):
        load_trace(str(binary))


def test_load_trace_refuses_oversized_files(tmp_path, monkeypatch):
    path = tmp_path / "big.js"
    path.write_text(SMALL, encoding="utf-8")
    monkeypatch.setattr(trace, "MAX_TRACE_BYTES", 10)
    with pytest.raises(TraceError, match="larger than"):
        load_trace(str(path))


# ------------------------------------------------------------------ download


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError(trace.TRACE_URL, code, "error", headers, None)


@pytest.fixture
def payload(monkeypatch):
    data = SMALL.encode("utf-8")
    monkeypatch.setattr(trace, "TRACE_SHA256", hashlib.sha256(data).hexdigest())
    sleeps = []
    monkeypatch.setattr(trace.time, "sleep", sleeps.append)
    return data, sleeps


def test_fetch_writes_a_verified_file(tmp_path, payload):
    data, _ = payload
    seen = {}

    def opener(request, timeout):
        seen["agent"] = request.get_header("User-agent")
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        return FakeResponse(data)

    dest = tmp_path / "trace.js"
    assert fetch_trace(str(dest), timeout=7, opener=opener) == len(data)
    assert dest.read_bytes() == data
    assert seen == {"agent": "mergedoc/0.1.0", "url": trace.TRACE_URL, "timeout": 7}
    assert [p.name for p in tmp_path.iterdir()] == ["trace.js"]


def test_fetch_rejects_a_file_with_the_wrong_checksum(tmp_path, payload):
    dest = tmp_path / "trace.js"
    with pytest.raises(TraceError, match="SHA-256"):
        fetch_trace(str(dest), opener=lambda request, timeout: FakeResponse(b"tampered"))
    assert not dest.exists()


def test_fetch_retries_after_429_and_honours_retry_after(tmp_path, payload):
    data, sleeps = payload
    answers = [http_error(429, "3"), http_error(503), FakeResponse(data)]

    def opener(request, timeout):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    fetch_trace(str(tmp_path / "t.js"), opener=opener)
    assert sleeps == [3.0, 2.0]


def test_fetch_gives_up_after_three_failures(tmp_path, payload):
    _, sleeps = payload
    calls = []

    def opener(request, timeout):
        calls.append(1)
        raise TimeoutError("timed out")

    with pytest.raises(TraceError, match="download failed"):
        fetch_trace(str(tmp_path / "t.js"), opener=opener)
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


def test_fetch_does_not_retry_a_404(tmp_path, payload):
    calls = []

    def opener(request, timeout):
        calls.append(1)
        raise http_error(404)

    with pytest.raises(TraceError, match="HTTP 404"):
        fetch_trace(str(tmp_path / "t.js"), opener=opener)
    assert len(calls) == 1


def test_fetch_refuses_oversized_downloads(tmp_path, payload, monkeypatch):
    monkeypatch.setattr(trace, "MAX_TRACE_BYTES", 8)
    with pytest.raises(TraceError, match="larger than expected"):
        fetch_trace(str(tmp_path / "t.js"), opener=lambda r, timeout: FakeResponse(b"x" * 100))


@pytest.mark.parametrize(
    "url",
    [
        "http://raw.githubusercontent.com/automerge/automerge-perf/x/editing-trace.js",
        "https://example.com/editing-trace.js",
        "file:///etc/passwd",
    ],
)
def test_fetch_only_talks_https_to_the_allowlisted_host(tmp_path, url):
    def opener(request, timeout):  # pragma: no cover - must not be reached
        raise AssertionError("network must not be touched")

    with pytest.raises(TraceError, match="allowlist"):
        fetch_trace(str(tmp_path / "t.js"), url=url, opener=opener)


def test_retry_delay_ignores_nonsense_headers():
    assert trace._retry_delay("soon", 2) == 2.0
    assert trace._retry_delay("9999", 1) == 30.0
    assert trace._retry_delay("-5", 1) == 0.0


# ----------------------------------------------------------------- benchmark


def test_bench_on_the_real_fixture(trace_path):
    edits, final = load_trace(trace_path)
    result = run_bench(edits, final, repeats=1)
    assert result["ok"] and all(result["checks"].values())
    assert result["trace"] == {
        "edits": 3000,
        "inserted_chars": 2424,
        "deleted_chars": 576,
        "final_chars": 1848,
        "final_utf8_bytes": 1848,
    }
    assert result["doc"]["tombstones"] == 576
    assert result["replay_with_updates"]["updates"] == 3000
    assert result["save"]["bytes"] > 1848 and result["full_update"]["bytes"] > 1848
    assert result["memory"]["after_replay_bytes"] > 0
    report = format_report(result)
    assert "3,000 edits" in report and "FAILED" not in report


def test_bench_reports_a_wrong_final_text(trace_path):
    edits, final = load_trace(trace_path)
    result = run_bench(edits, final + "!", repeats=1, measure_memory=False)
    assert not result["ok"]
    assert "memory" not in result
    assert "FAILED" in format_report(result)
