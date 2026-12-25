import itertools
import random

import pytest

from mergedoc import DecodeError, Doc
from mergedoc.encoding import decode_state_vector, encode_state_vector

from .conftest import sync


def capture(doc):
    out = []
    doc.on_update(out.append)
    return out


def scripted_doc(rid=1):
    """A doc with a bit of everything, plus the list of updates that built it."""
    doc = Doc(rid)
    ups = capture(doc)
    t = doc.get_text()
    t.insert(0, "Hello")
    t.insert(5, " world")
    t.delete(0, 1)
    t.insert(0, "J")
    m = doc.get_map()
    m.set("k", 1)
    m.set_text("body").insert(0, "nested 😀")
    s = doc.get_orset()
    s.add("x")
    s.add(1)
    s.remove("x")
    doc.get_counter().increment(5)
    doc.get_array().insert(0, [1, None, "z"])
    m.delete("k")
    return doc, ups


def test_updates_apply_in_any_order_with_duplicates():
    a, ups = scripted_doc()
    for seed in range(20):
        rng = random.Random(seed)
        shuffled = ups + rng.sample(ups, len(ups) // 2)
        rng.shuffle(shuffled)
        b = Doc(2)
        for update in shuffled:
            b.apply_update(update)
        assert b.pending() == 0
        assert b.to_json() == a.to_json()
        assert b.save() == a.save()
        b.check()


def test_all_orderings_of_concurrent_updates_converge():
    docs = [Doc(i + 1) for i in range(4)]
    updates = []
    for i, doc in enumerate(docs):
        ups = capture(doc)
        doc.get_text().insert(0, "abcd"[i] * 2)
        doc.get_map().set("k", i)
        doc.get_orset().add("e")
        doc.get_counter().increment(i)
        updates.append(ups)
    flat = [u for ups in updates for u in ups]
    results = set()
    rng = random.Random(0)
    for _ in range(60):
        order = flat[:]
        rng.shuffle(order)
        d = Doc(99)
        for u in order:
            d.apply_update(u)
        results.add(d.save())
    assert len(results) == 1
    for perm in itertools.permutations(range(4)):
        d = Doc(98)
        for i in perm:
            for u in updates[i]:
                d.apply_update(u)
        assert d.save() in results


def test_applying_an_update_twice_changes_nothing():
    a, _ = scripted_doc()
    b = Doc(2)
    full = a.encode_update()
    b.apply_update(full)
    before = b.save()
    b.apply_update(full)
    b.apply_update(full)
    assert b.save() == before == a.save()


def test_delta_sync_sends_only_what_is_missing():
    a, b = Doc(1), Doc(2)
    a.get_text().insert(0, "x" * 5000)
    sync(a, b)
    a.get_text().append("tail")
    delta = a.encode_update(b.state_vector())
    assert len(delta) < 40
    assert len(a.encode_update()) > 5000
    b.apply_update(delta)
    assert str(b.get_text()) == "x" * 5000 + "tail"
    assert len(a.encode_update(b.state_vector())) < 20  # nothing left to send


def test_delete_that_arrives_before_its_insert_is_remembered():
    a = Doc(1)
    ups = capture(a)
    a.get_text().insert(0, "abc")
    a.get_text().delete(1)
    b = Doc(2)
    b.apply_update(ups[1])  # the delete first
    assert str(b.get_text()) == ""
    b.apply_update(ups[0])
    assert str(b.get_text()) == "ac"
    assert b.save() == a.save()


def test_items_wait_for_what_they_depend_on():
    a = Doc(1)
    ups = capture(a)
    t = a.get_map().set_text("body")  # update 0 creates the container
    t.insert(0, "one")  # update 1 needs update 0
    t.insert(3, " two")  # update 2 needs update 1
    b = Doc(2)
    b.apply_update(ups[2])
    b.apply_update(ups[1])
    assert b.pending() == 2 and b.to_json() == {}
    b.apply_update(ups[0])
    assert b.pending() == 0 and b.to_json() == {"map": {"body": "one two"}}


def test_overlapping_runs_are_trimmed_not_duplicated():
    a = Doc(1)
    t = a.get_text()
    t.insert(0, "abcdef")
    early = a.encode_update()  # items 0..5
    t.append("ghij")
    late = a.encode_update({1: 3})  # items 3..9, overlapping the first update
    b = Doc(2)
    b.apply_update(early)
    b.apply_update(late)
    assert str(b.get_text()) == "abcdefghij"
    c = Doc(3)
    c.apply_update(late)  # arrives first: has to wait for items 0..2
    assert str(c.get_text()) == "" and c.pending() == 1
    c.apply_update(early)
    assert str(c.get_text()) == "abcdefghij" and c.pending() == 0
    c.check()


def test_transact_groups_edits_into_one_update():
    a = Doc(1)
    ups = capture(a)
    with a.transact():
        a.get_text().insert(0, "abc")
        a.get_text().delete(1)
        a.get_counter().increment(2)
        with a.transact():  # nesting is allowed
            a.get_map().set("k", "v")
    assert len(ups) == 1
    b = Doc(2)
    b.apply_update(ups[0])
    assert b.to_json() == a.to_json() == {"counter": 2, "map": {"k": "v"}, "text": "ac"}


def test_transact_sends_partial_work_if_the_block_raises():
    a = Doc(1)
    ups = capture(a)
    with pytest.raises(RuntimeError), a.transact():
        a.get_text().insert(0, "kept")
        raise RuntimeError("boom")
    assert len(ups) == 1 and str(a.get_text()) == "kept"


def test_state_vector_round_trip_and_validation():
    vector = {5: 10, 2**48: 1, 7: 0}
    data = encode_state_vector(vector)
    assert decode_state_vector(data) == {5: 10, 2**48: 1}
    with pytest.raises(DecodeError):
        decode_state_vector(data[:-1])
    with pytest.raises(DecodeError):
        decode_state_vector(data + b"\x00")
    with pytest.raises(DecodeError):
        decode_state_vector(b"nope")
    with pytest.raises(TypeError):
        decode_state_vector("text")


def test_three_way_offline_editing_converges():
    docs = [Doc(i + 1) for i in range(3)]
    docs[0].get_text().insert(0, "The quick fox")
    sync(docs[0], docs[1])
    sync(docs[0], docs[2])
    docs[0].get_text().insert(10, "brown ")
    docs[1].get_text().insert(10, "red ")
    docs[2].get_text().delete(0, 4)
    docs[2].get_text().append("!")
    for a, b in ((0, 1), (1, 2), (0, 2), (0, 1)):
        sync(docs[a], docs[b])
    texts = {str(d.get_text()) for d in docs}
    assert texts == {"quick brown red fox!"}
    assert len({d.save() for d in docs}) == 1


def test_delete_set_lists_ranges():
    a = Doc(1)
    a.get_text().insert(0, "abcdefgh")
    a.get_text().delete(1, 3)
    a.get_text().delete(3, 1)
    assert a.delete_set() == {1: [(1, 4), (6, 7)]}
