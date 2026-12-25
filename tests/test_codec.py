import math
import struct

import pytest

from mergedoc.codec import INT_MAX, INT_MIN, DecodeError, Reader, Writer, check_scalar


@pytest.mark.parametrize("value", [0, 1, 127, 128, 16383, 16384, 2**32, 2**63, 2**64 - 1])
def test_uint_round_trip(value):
    w = Writer()
    w.uint(value)
    r = Reader(w.getvalue())
    assert r.uint() == value
    r.expect_end()


@pytest.mark.parametrize("value", [0, -1, 1, -64, 64, INT_MIN, INT_MAX, -(2**40), 2**40])
def test_sint_round_trip(value):
    w = Writer()
    w.sint(value)
    assert Reader(w.getvalue()).sint() == value


def test_small_numbers_take_one_byte():
    w = Writer()
    w.uint(127)
    w.sint(-64)
    assert len(w.getvalue()) == 2


SCALARS = [
    None,
    True,
    False,
    0,
    -7,
    INT_MAX,
    INT_MIN,
    1.5,
    -0.0,
    float("inf"),
    "",
    "plain",
    "naïve café",
    "emoji 😀 and family 👨‍👩‍👧",
    "line1\r\nline2",
    "C:\\Users\\me\\file.txt",
    "\ud83d",  # a lone surrogate must not crash the encoder
    b"",
    b"\x00\xff",
]


@pytest.mark.parametrize("value", SCALARS, ids=repr)
def test_scalar_round_trip(value):
    w = Writer()
    w.scalar(value)
    r = Reader(w.getvalue())
    got = r.scalar()
    r.expect_end()
    assert type(got) is type(value)
    assert got == value
    if isinstance(value, float):
        assert math.copysign(1, got) == math.copysign(1, value)


def test_nan_round_trips():
    w = Writer()
    w.scalar(float("nan"))
    assert math.isnan(Reader(w.getvalue()).scalar())


def test_truncated_inputs_raise_decode_error():
    w = Writer()
    w.scalar("hello world")
    data = w.getvalue()
    for cut in range(len(data)):
        with pytest.raises(DecodeError):
            Reader(data[:cut]).scalar()


def test_overlong_varint_is_rejected():
    with pytest.raises(DecodeError, match="longer than 10 bytes"):
        Reader(b"\x80" * 11 + b"\x01").uint()


def test_varint_over_64_bits_is_rejected():
    with pytest.raises(DecodeError, match="64 bits"):
        Reader(b"\xff" * 9 + b"\x7f").uint()


def test_count_larger_than_remaining_data_is_rejected():
    w = Writer()
    w.uint(4_000_000_000)
    with pytest.raises(DecodeError, match="count"):
        Reader(w.getvalue() + b"abc").count()


def test_unknown_value_tag_and_bad_utf8():
    with pytest.raises(DecodeError, match="unknown value tag"):
        Reader(b"\x63").scalar()
    with pytest.raises(DecodeError, match="UTF-8"):
        Reader(b"\x05\x02\xff\xfe").scalar()


def test_float_needs_eight_bytes():
    with pytest.raises(DecodeError):
        Reader(b"\x04" + struct.pack("<d", 1.0)[:5]).scalar()


def test_expect_end_flags_trailing_bytes():
    r = Reader(b"\x00\x00")
    r.byte()
    with pytest.raises(DecodeError, match="extra bytes"):
        r.expect_end()


@pytest.mark.parametrize("bad", [[1], {"a": 1}, object(), (1, 2), 2**63, -(2**63) - 1])
def test_check_scalar_rejects_unsupported_values(bad):
    with pytest.raises((TypeError, ValueError)):
        check_scalar(bad)
