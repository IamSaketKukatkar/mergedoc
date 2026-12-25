import random

import pytest

from mergedoc import Doc
from mergedoc.sequence import MAX_BLOCK


def test_insert_delete_basics():
    t = Doc(1).get_text()
    t.insert(0, "Hello")
    t.append(" world")
    t.insert(5, ",")
    assert str(t) == "Hello, world"
    t.delete(0, 7)
    assert t.to_string() == "world"
    assert len(t) == 5
    t.delete(4)
    assert str(t) == "worl"


def test_empty_document_and_no_op_edits():
    doc = Doc(1)
    t = doc.get_text()
    assert str(t) == "" and len(t) == 0
    t.insert(0, "")
    t.delete(0, 0)
    assert doc.state_vector() == {}
    assert doc.to_json() == {}
    assert Doc.load(doc.save()).to_json() == {}


@pytest.mark.parametrize("seed", range(6))
def test_single_replica_matches_a_plain_python_list(seed):
    """Differential test: with one writer a Text must behave exactly like a list."""
    rng = random.Random(seed)
    doc = Doc(1)
    t = doc.get_text()
    model: list[str] = []
    for _ in range(3000):
        if model and rng.random() < 0.35:
            i = rng.randrange(len(model))
            n = min(len(model) - i, rng.randint(1, 6))
            t.delete(i, n)
            del model[i : i + n]
        else:
            i = rng.choice([0, len(model), rng.randint(0, len(model))])
            s = "".join(rng.choice("abcdé😀\n") for _ in range(rng.randint(1, 8)))
            t.insert(i, s)
            model[i:i] = s
        assert len(t) == len(model)
    assert str(t) == "".join(model)
    doc.check()
    assert Doc.load(doc.save()).get_text().to_string() == "".join(model)


def test_unicode_emoji_and_crlf_are_kept_exactly():
    t = Doc(1).get_text()
    s = "naïve 😀 日本語\r\nsecond line\ttab \U0001f468\u200d\U0001f469\u200d\U0001f467"
    t.insert(0, s)
    assert str(t) == s
    assert len(t) == len(s)  # positions are code points
    t.delete(6, 1)  # the emoji is one position
    assert str(t) == s[:6] + s[7:]


def test_lone_surrogate_survives_save_and_sync():
    a = Doc(1)
    a.get_text().insert(0, "a\ud83db")
    b = Doc(2)
    b.apply_update(a.encode_update())
    assert str(b.get_text()) == "a\ud83db"
    assert str(Doc.load(a.save()).get_text()) == "a\ud83db"


def test_huge_paste_splits_blocks_and_round_trips():
    doc = Doc(1)
    t = doc.get_text()
    big = "0123456789" * 30_000  # 300,000 characters in one insert
    t.insert(0, big)
    t.insert(150_000, "MIDDLE")
    t.delete(10, 100_000)
    expect = (big[:150_000] + "MIDDLE" + big[150_000:])[:10] + (
        big[:150_000] + "MIDDLE" + big[150_000:]
    )[100_010:]
    assert str(t) == expect
    assert max(len(b.items) for b in t._seq.blocks) <= MAX_BLOCK
    doc.check()
    other = Doc(2)
    other.apply_update(doc.encode_update())
    assert str(other.get_text()) == expect
    assert Doc.load(doc.save()).save() == doc.save()


def test_delete_spans_tombstones_and_block_boundaries():
    doc = Doc(1)
    t = doc.get_text()
    t.insert(0, "x" * 1000)
    for i in range(0, 400, 2):  # punch holes so later deletes must skip tombstones
        t.delete(i // 2 + 100, 1)
    before = str(t)
    t.delete(50, 600)
    assert str(t) == before[:50] + before[650:]
    doc.check()


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.insert(-1, "x"),
        lambda t: t.insert(4, "x"),
        lambda t: t.delete(3),
        lambda t: t.delete(1, 3),
        lambda t: t.delete(-1, 1),
    ],
)
def test_out_of_range_positions_raise_index_error(call):
    t = Doc(1).get_text()
    t.insert(0, "abc")
    with pytest.raises(IndexError):
        call(t)
    assert str(t) == "abc"


def test_wrong_argument_types_are_rejected():
    t = Doc(1).get_text()
    with pytest.raises(TypeError):
        t.insert(0, 5)
    with pytest.raises(TypeError):
        t.insert("0", "x")
    with pytest.raises(TypeError):
        t.delete(0.0, 1)
    with pytest.raises(ValueError):
        t.delete(0, -1)


def test_replica_id_validation():
    for bad in (-1, 2**63, "a", 1.5):
        with pytest.raises(ValueError):
            Doc(bad)
    assert Doc().replica_id != Doc().replica_id


def test_ids_expose_tombstones_only_on_request():
    t = Doc(7).get_text()
    t.insert(0, "abc")
    t.delete(1)
    assert t.ids() == [(7, 0), (7, 2)]
    assert t.ids(include_deleted=True) == [(7, 0), (7, 1), (7, 2)]
