"""Scenarios taken from the Fugue paper, plus unit tests for the oracle."""

from mergedoc import Doc
from mergedoc.mutants import find
from mergedoc.oracle import (
    END,
    START,
    check_maximal_non_interleaving,
    is_subsequence,
    origins_for_insert,
)

from .conftest import sync


def capture(doc):
    out = []
    doc.on_update(out.append)
    return out


def test_first_insert_after_a_node_becomes_its_right_child():
    """Figure 4(a): a has no right children, so g hangs to its right."""
    doc = Doc(1)
    t = doc.get_text()
    t.insert(0, "a")
    t.insert(1, "g")
    a, g = list(t._seq.iter_nodes())
    assert g.parent is a and g.right_side


def test_second_insert_at_the_same_spot_becomes_a_left_child():
    """Figure 4(b): a already has a right child g, so h hangs to the left of g."""
    doc = Doc(1)
    t = doc.get_text()
    t.insert(0, "a")
    t.insert(1, "g")
    t.insert(1, "h")
    a, h, g = list(t._seq.iter_nodes())
    assert str(t) == "ahg"
    assert h.parent is g and not h.right_side
    assert a.right is g  # the tree stayed binary: no same-side siblings


def test_deleted_nodes_still_anchor_new_ones():
    a, b = Doc(1), Doc(2)
    a.get_text().insert(0, "abc")
    sync(a, b)
    a.get_text().delete(1)  # delete "b" ...
    b.get_text().insert(2, "X")  # ... while the other replica types right after it
    sync(a, b)
    assert str(a.get_text()) == str(b.get_text()) == "aXc"


def test_concurrent_forward_runs_do_not_interleave():
    a, b = Doc(1), Doc(2)
    for ch in "Hello":
        a.get_text().append(ch)
    for ch in "World":
        b.get_text().append(ch)
    sync(a, b)
    assert str(a.get_text()) == str(b.get_text())
    assert str(a.get_text()) in ("HelloWorld", "WorldHello")


def test_concurrent_backward_runs_do_not_interleave():
    """Figure 2: both users prepend, one character at a time."""
    a, b = Doc(1), Doc(2)
    for ch in reversed("milk"):
        a.get_text().insert(0, ch)
    for ch in reversed("eggs"):
        b.get_text().insert(0, ch)
    sync(a, b)
    assert str(a.get_text()) == str(b.get_text())
    assert str(a.get_text()) in ("milkeggs", "eggsmilk")


def figure7() -> str:
    """Figure 7, arranged so that Y's ID is lower than X's.

    Replicas 1-3 insert A, B, C concurrently into an empty list (ID order
    gives ABC). Replica 5 sees only A and C and types X between them;
    replica 4 sees only A and B and types Y between them.
    """
    docs = {i: Doc(i) for i in range(1, 6)}
    ups = {i: capture(d) for i, d in docs.items()}
    for i, ch in ((1, "A"), (2, "B"), (3, "C")):
        docs[i].get_text().insert(0, ch)
    docs[5].apply_update(ups[1][0])
    docs[5].apply_update(ups[3][0])
    assert str(docs[5].get_text()) == "AC"
    docs[5].get_text().insert(1, "X")
    docs[4].apply_update(ups[1][0])
    docs[4].apply_update(ups[2][0])
    assert str(docs[4].get_text()) == "AB"
    docs[4].get_text().insert(1, "Y")
    everything = [u for i in docs for u in ups[i]]
    results = set()
    for order in (everything, everything[::-1]):
        d = Doc(9)
        for u in order:
            d.apply_update(u)
        results.add(str(d.get_text()))
    assert len(results) == 1
    return results.pop()


def test_figure_7_gives_the_only_maximally_non_interleaving_order():
    assert figure7() == "AXYBC"


def test_figure_7_is_where_plain_fugue_differs():
    with find("plain-fugue-order").patch():
        assert figure7() == "AYXBC"  # Y is no longer next to B
    assert figure7() == "AXYBC"  # the patch was undone


# ------------------------------------------------------------------ oracle


def rules(order, origins, **kw):
    return sorted({v.rule for v in check_maximal_non_interleaving(order, origins, **kw)})


def test_oracle_accepts_a_simple_typed_run():
    origins = {1: (START, END), 2: (1, END), 3: (2, END)}
    assert rules([1, 2, 3], origins) == []


def test_oracle_flags_forward_interleaving():
    # 2 was typed right after 1, yet 9 ended up between them.
    origins = {1: (START, END), 2: (1, END), 9: (START, END)}
    assert rules([1, 9, 2], origins) == ["forward"]


def test_oracle_flags_backward_interleaving():
    # 2 then 1 were prepended by one user, 8 then 7 by another; shuffled together.
    origins = {2: (START, END), 1: (START, 2), 8: (START, END), 7: (START, 8)}
    assert "backward" in rules([7, 1, 8, 2], origins, check_ids=False)
    assert rules([1, 2, 7, 8], origins) == []


def test_oracle_flags_wrong_tie_break():
    origins = {1: (START, END), 2: (START, END)}
    assert rules([2, 1], origins) == ["tie-break"]
    assert rules([2, 1], origins, check_ids=False) == []


def test_oracle_allows_the_lemma_5_exception():
    """Figure 6: AXBC is right even though X is not next to its right origin C."""
    origins = {"A": (START, END), "B": (START, END), "C": (START, END), "X": ("A", "C")}
    assert rules(["A", "X", "B", "C"], origins) == []
    assert "forward" in rules(["A", "B", "X", "C"], origins)


def test_oracle_figure_7():
    origins = {
        "A": (START, END),
        "B": (START, END),
        "C": (START, END),
        "X": ("A", "C"),
        "Y": ("A", "B"),
    }
    assert rules(list("AXYBC"), origins, check_ids=False) == []
    assert rules(list("AYXBC"), origins, check_ids=False) == ["backward"]


def test_origins_for_insert():
    order = ["a", "dead", "b"]
    visible = ["a", "b"]
    assert origins_for_insert(order, visible, 0) == (START, "a")
    assert origins_for_insert(order, visible, 1) == ("a", "dead")  # tombstones count
    assert origins_for_insert(order, visible, 2) == ("b", END)
    assert origins_for_insert([], [], 0) == (START, END)


def test_is_subsequence():
    assert is_subsequence([1, 3], [1, 2, 3])
    assert is_subsequence([], [1])
    assert not is_subsequence([3, 1], [1, 2, 3])
