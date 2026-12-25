import pytest

from mergedoc import Array, Counter, Doc, Map, ORSet, Text

from .conftest import sync


def test_map_set_get_delete():
    m = Doc(1).get_map()
    m.set("a", 1)
    m.set("b", "two")
    m.set("a", None)
    assert m.get("a") is None and "a" in m
    assert m["b"] == "two"
    assert m.keys() == ["a", "b"] and len(m) == 2
    m.delete("a")
    m.delete("never-set")  # deleting a missing key is a no-op
    assert "a" not in m and m.get("a", "gone") == "gone"
    with pytest.raises(KeyError):
        m["a"]
    assert m.to_json() == {"b": "two"}


def test_map_last_writer_wins_and_ties_go_to_higher_replica():
    a, b = Doc(1), Doc(2)
    a.get_map().set("k", "from-1")
    b.get_map().set("k", "from-2")  # same clock (1) on both: replica 2 wins the tie
    sync(a, b)
    assert a.get_map()["k"] == b.get_map()["k"] == "from-2"
    a.get_map().set("k", "later")  # clock 2 beats clock 1 regardless of replica
    sync(a, b)
    assert b.get_map()["k"] == "later"


def test_map_delete_loses_to_a_later_concurrent_set():
    a, b = Doc(1), Doc(2)
    a.get_map().set("k", 1)
    sync(a, b)
    a.get_map().delete("k")
    b.get_map().set("k", 2)
    b.get_map().set("k", 3)  # clock 3 > the delete's clock 2
    sync(a, b)
    assert a.to_json() == b.to_json() == {"map": {"k": 3}}


def test_map_rejects_bad_keys_and_values():
    m = Doc(1).get_map()
    with pytest.raises(TypeError):
        m.set(1, "x")
    with pytest.raises(TypeError):
        m.set("k", [1, 2])
    with pytest.raises(ValueError):
        m.set("k", 2**63)
    m.set("zero", 0)  # 0 is a value, not a container kind
    assert m["zero"] == 0


def test_nested_containers_build_a_json_like_document():
    a = Doc(1)
    root = a.get_map("doc")
    root.set("title", "Plan")
    body = root.set_text("body")
    body.insert(0, "Hello")
    tags = root.set_orset("tags")
    tags.add("draft")
    votes = root.set_counter("votes")
    votes.increment(3)
    meta = root.set_map("meta")
    meta.set("author", "sk")
    steps = meta.set_array("steps")
    steps.insert(0, [1, "two", None, 2.5])
    assert isinstance(body, Text) and isinstance(tags, ORSet)
    assert isinstance(votes, Counter) and isinstance(meta, Map) and isinstance(steps, Array)
    expect = {
        "doc": {
            "title": "Plan",
            "body": "Hello",
            "tags": ["draft"],
            "votes": 3,
            "meta": {"author": "sk", "steps": [1, "two", None, 2.5]},
        }
    }
    assert a.to_json() == expect
    b = Doc(2)
    b.apply_update(a.encode_update())
    assert b.to_json() == expect
    b.get_map("doc")["body"].append(" there")  # edit through the synced handle
    sync(a, b)
    assert str(body) == "Hello there"
    assert Doc.load(a.save()).to_json() == a.to_json()


def test_concurrent_nested_creation_keeps_one_winner_everywhere():
    a, b = Doc(1), Doc(2)
    a.get_map().set_text("body").insert(0, "from a")
    b.get_map().set_text("body").insert(0, "from b")
    sync(a, b)
    assert a.to_json() == b.to_json() == {"map": {"body": "from b"}}


def test_orset_add_wins_over_concurrent_remove():
    a, b = Doc(1), Doc(2)
    a.get_orset().add("x")
    sync(a, b)
    a.get_orset().remove("x")  # removes the addition it has seen
    b.get_orset().add("x")  # a new addition that a has not seen
    sync(a, b)
    assert "x" in a.get_orset() and "x" in b.get_orset()
    assert a.get_orset().values() == ["x"]
    assert a.get_orset().remove("x") is True
    sync(a, b)
    assert a.to_json() == b.to_json() == {"set": []}


def test_orset_keeps_one_true_and_one_point_zero_apart():
    s = Doc(1).get_orset()
    for elem in (1, True, 1.0, "1", None, b"1"):
        s.add(elem)
    s.add(1)  # adding twice still means one element
    assert len(s) == 6
    assert s.remove(True) and True not in s and 1 in s and 1.0 in s
    assert s.remove("missing") is False
    assert [1, 2] not in s  # unhashable: simply not a member
    with pytest.raises(ValueError):
        s.add(float("nan"))
    with pytest.raises(TypeError):
        s.add([1])


def test_counter_adds_up_across_replicas():
    a, b = Doc(1), Doc(2)
    a.get_counter().increment(5)
    b.get_counter().decrement(2)
    b.get_counter().increment()
    sync(a, b)
    sync(a, b)  # syncing again must not count anything twice
    assert a.get_counter().value == b.get_counter().value == 4
    with pytest.raises(TypeError):
        a.get_counter().increment(1.5)
    with pytest.raises(TypeError):
        a.get_counter().increment(True)


def test_array_holds_scalars():
    arr = Doc(1).get_array()
    arr.insert(0, [1, "a", None])
    arr.append(b"\x00")
    arr.delete(1)
    assert arr.to_list() == [1, None, b"\x00"]
    assert arr[0] == 1 and arr[-1] == b"\x00" and len(arr) == 3
    with pytest.raises(IndexError):
        arr[3]
    with pytest.raises(TypeError):
        arr.insert(0, [[1]])
    with pytest.raises(TypeError):
        arr["0"]


def test_same_name_different_types_do_not_collide():
    doc = Doc(1)
    doc.get_text("x").insert(0, "t")
    doc.get_counter("x").increment(2)
    assert doc.to_json() == {"x": "t", "x#counter": 2}
    assert Doc.load(doc.save()).to_json() == doc.to_json()
    with pytest.raises(TypeError):
        doc.get_text(5)


def test_repr_is_readable():
    doc = Doc(1)
    doc.get_text().insert(0, "hi")
    assert repr(doc.get_text()) == "<Text 'hi'>"
