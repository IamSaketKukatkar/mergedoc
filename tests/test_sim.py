import pytest

from mergedoc import Doc
from mergedoc.interleave import FugueMaxList, random_session, run_trials, shopping_list_demo
from mergedoc.mutants import MUTANTS, find, hunt
from mergedoc.rga import RgaList
from mergedoc.sequence import Sequence
from mergedoc.sim import PROFILES, SimConfig, Simulation, run_many, run_seed
from mergedoc.types import Map, ORSet


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_clean_build_passes_every_check(profile):
    failed, totals = run_many(120, PROFILES[profile])
    assert [str(f.failures[0]) for f in failed] == []
    assert totals["seeds"] == 120 and totals["edits"] > 10_000
    if profile == "lossy":
        assert totals["dropped"] > 0 and totals["partitions"] > 0 and totals["reloads"] > 0
    else:
        assert totals["dropped"] == 0 and totals["duplicated"] > 0


def test_a_seed_is_fully_deterministic():
    one, two = Simulation(42), Simulation(42)
    r1, r2 = one.run(), two.run()
    assert (r1.edits, r1.sent, r1.delivered, r1.dropped) == (
        r2.edits,
        r2.sent,
        r2.delivered,
        r2.dropped,
    )
    assert one.docs[0].save() == two.docs[0].save()
    other = Simulation(43)
    other.run()
    assert other.docs[0].save() != one.docs[0].save()


def test_more_replicas_and_longer_stories():
    config = SimConfig(replicas=5, steps=400)
    failed, totals = run_many(10, config, first_seed=1000)
    assert not failed
    assert totals["edits"] > 3000


def test_two_replicas_with_heavy_loss_still_converge():
    config = SimConfig(replicas=2, loss=0.5, duplicate=0.5, partition=0.1)
    assert run_many(40, config)[0] == []


@pytest.mark.parametrize("mutant", MUTANTS, ids=lambda m: m.name)
def test_every_planted_bug_is_caught(mutant):
    found = hunt(mutant, 400)
    assert found["caught"], f"the simulator missed: {mutant.bug}"
    assert found["check"] and found["detail"]
    assert run_seed(found["seed"], PROFILES[found["profile"]]).ok  # and the fix passes


def test_mutants_are_removed_after_use():
    originals = (
        Sequence._right_sibling_index,
        Sequence._use_right_child,
        Map._wins,
        ORSet._remove,
        Doc._offer,
        Doc._integrate,
        Doc.encode_update,
        Doc._buffer_delete,
    )
    for mutant in MUTANTS:
        with mutant.patch():
            pass
    with pytest.raises(RuntimeError), find("arrival-order").patch():
        raise RuntimeError("even when the block fails")
    assert originals == (
        Sequence._right_sibling_index,
        Sequence._use_right_child,
        Map._wins,
        ORSet._remove,
        Doc._offer,
        Doc._integrate,
        Doc.encode_update,
        Doc._buffer_delete,
    )
    with pytest.raises(KeyError):
        find("no-such-bug")


def test_a_failure_names_the_check_step_and_seed():
    with find("arrival-order").patch():
        result = run_seed(0)
    assert not result.ok and result.seed == 0
    text = str(result.failures[0])
    assert text.startswith("[") and "at step" in text


def test_a_crash_inside_a_story_is_reported_not_raised():
    with find("no-left-children").patch():
        results = [run_seed(seed) for seed in range(5)]
    assert all(not r.ok for r in results)


# ------------------------------------------------------- interleaving harness


def test_shopping_list_fuguemax_keeps_each_persons_items_together():
    assert shopping_list_demo(FugueMaxList) in (
        ["bread", "eggs", "milk", "plums", "pears", "apples"],
        ["plums", "pears", "apples", "bread", "eggs", "milk"],
    )


def test_shopping_list_rga_shuffles_them_together():
    assert shopping_list_demo(RgaList) == ["plums", "bread", "pears", "eggs", "apples", "milk"]


def test_trials_separate_the_three_algorithms():
    clean = run_trials(FugueMaxList, 400)
    assert (clean["diverged"], clean["forward"], clean["backward"], clean["tie-break"]) == (0,) * 4
    rga = run_trials(RgaList, 400, check_ids=False)
    assert rga["diverged"] == 0 and rga["forward"] == 0  # RGA converges, forward is fine
    assert rga["backward"] > 100  # but backward runs interleave often
    with find("plain-fugue-order").patch():
        fugue = run_trials(FugueMaxList, 400)
    assert fugue["diverged"] == 0 and fugue["forward"] == 0
    assert 0 < fugue["backward"] < 20  # rare, as the paper says
    assert fugue["first_bad_seed"] is not None


def test_rga_and_fuguemax_agree_when_there_is_no_concurrency():
    for factory in (RgaList, FugueMaxList):
        rep = factory(1)
        rep.insert(0, "a")
        rep.insert(1, "c")
        rep.insert(1, "b")
        rep.delete(0)
        assert rep.values() == ["b", "c"]
        assert len(rep.order()) == 3 and len(rep.visible()) == 2


def test_random_session_is_deterministic():
    one = random_session(FugueMaxList, 5).replicas[0].values()
    two = random_session(FugueMaxList, 5).replicas[0].values()
    assert one == two
