"""Blocking recall, and refusing to build a super-patient.

Two gaps that are the same gap from opposite ends. Blocking decides which pairs
are ever COMPARED; transitive closure decides which comparisons are allowed to
COMBINE. One bounds recall from below, the other threatens precision from
above, and no amount of scoring fixes either.

Nothing here needs a reference library.
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import blocking as B
import mpi
import run_em as R


# ---------------------------------------------------------------- soundex
def test_soundex_survives_the_typo_class_that_defeats_a_literal_key():
    """The whole reason the phonetic pass exists."""
    assert B.soundex("robert") == B.soundex("rupert")
    assert B.soundex("nguyen") == B.soundex("nguyenn")
    assert B.soundex("") == ""


def test_soundex_keeps_the_first_letter_which_is_its_main_weakness():
    """Stated rather than hidden. `Smith` and `Xmith` differ in exactly the
    place Soundex refuses to normalise, so the phonetic pass does NOT rescue a
    first-character typo -- which is why it is one pass among several."""
    assert B.soundex("smith") != B.soundex("xmith")


# --------------------------------------------------------------- blocking
@pytest.fixture(scope="module")
def population():
    return R.build_population(n_people=900, seed=13)


def test_a_single_pass_misses_real_duplicates(population):
    """BLOCKING RECALL IS A CEILING NOTHING DOWNSTREAM CAN LIFT."""
    single = mpi.Matcher(fields=R.FIELDS).candidate_pairs(population)
    recall = B.blocking_recall(population, single)
    assert recall["recall"] < 0.97


def test_several_passes_recover_them(population):
    pairs, _stats = B.candidate_pairs(population)
    recall = B.blocking_recall(population, pairs)
    assert recall["recall"] > 0.99


def test_the_union_can_only_help_recall(population):
    """A pair proposed by any pass is a candidate, so recall is monotone in
    the number of passes. The cost is compute, not correctness."""
    single = mpi.Matcher(fields=R.FIELDS).candidate_pairs(population)
    multi, _ = B.candidate_pairs(population)
    a = B.blocking_recall(population, single)["recall"]
    b = B.blocking_recall(population, multi)["recall"]
    assert b >= a


def test_more_recall_costs_more_pairs(population):
    """The honest trade. If this ever stopped being true the passes would be
    redundant with each other."""
    single = mpi.Matcher(fields=R.FIELDS).candidate_pairs(population)
    multi, _ = B.candidate_pairs(population)
    assert len(multi) > len(single)


def test_every_pass_states_what_it_survives():
    """A pass whose failure mode nobody can state is a pass nobody can reason
    about."""
    for _key, description in B.PASSES:
        assert "survives" in description or "defeated" in description


def test_a_key_with_a_missing_component_is_dropped(population):
    """Records missing the field would otherwise all land in one enormous
    block together and be compared with each other for no reason."""
    records = [{"id": "A", "last_name": "", "birth_date": "1970-01-01"},
               {"id": "B", "last_name": "", "birth_date": "1980-01-01"}]
    grouped = B.blocks_for(records, B._k_surname_year)
    assert grouped == {}


def test_oversized_blocks_are_skipped_and_reported(population):
    """Block size is QUADRATIC in pair count. A block that large means the key
    has stopped discriminating -- dropping it is reported, never silent."""
    _pairs, stats = B.candidate_pairs(population, max_block=3)
    assert any(s["oversized_blocks_skipped"] > 0 for s in stats)


# ------------------------------------------------------ transitive closure
def _rec(rid, dob="1970-01-01", sex="F"):
    return {"id": rid, "birth_date": dob, "sex": sex}


def test_naive_closure_builds_a_super_patient():
    """The failure this exists to prevent, demonstrated rather than asserted."""
    links = [("A", "B"), ("B", "C"), ("C", "D"), ("D", "E")]
    comps = B.connected_components(links)
    assert len(comps) == 1
    assert comps[0] == {"A", "B", "C", "D", "E"}


def test_an_over_long_chain_goes_to_review_not_to_merge():
    records = [_rec(x) for x in "ABCDE"]
    out = B.safe_components([("A", "B", 14.0), ("B", "C", 13.0),
                             ("C", "D", 12.1), ("D", "E", 15.0)],
                            records, max_size=4)
    assert out["merge"] == []
    assert len(out["review"]) == 1
    assert out["review"][0]["ids"] == list("ABCDE")


def test_an_internal_contradiction_is_caught_even_under_the_size_limit():
    """The size guard is not the only guard. A three-record chain bridged by a
    sparse record can still connect two people who actively disagree."""
    records = [_rec("A", "1970-01-01"), _rec("B", None),
               _rec("C", "1991-09-09")]
    out = B.safe_components([("A", "B", 13.0), ("B", "C", 13.0)],
                            records, max_size=4)
    assert out["merge"] == []
    assert "disagree on birth_date" in out["review"][0]["reasons"][0]


def test_a_missing_value_is_not_a_contradiction():
    """Treating absence as disagreement would split exactly the sparse records
    an MPI most needs to join."""
    records = [_rec("P", "1970-01-01"), _rec("Q", None)]
    out = B.safe_components([("P", "Q", 13.0)], records)
    assert [c["ids"] for c in out["merge"]] == [["P", "Q"]]


def test_a_clean_pair_still_merges():
    """A guard that refuses everything is not a guard, it is an outage."""
    records = [_rec("X"), _rec("Y")]
    out = B.safe_components([("X", "Y", 18.0)], records)
    assert out["merge"] and not out["review"]


def test_the_weakest_link_can_veto_a_component():
    """A component held together by one barely-above-threshold edge is one
    clerical decision from splitting."""
    records = [_rec("X"), _rec("Y")]
    out = B.safe_components([("X", "Y", 2.5)], records, min_edge_weight=8.0)
    assert out["merge"] == []
    assert "2.50 bits" in out["review"][0]["reasons"][0]


def test_a_refused_component_is_reviewed_as_a_unit_not_discarded():
    """The honest output is "these six are probably not all one person", not
    silence."""
    records = [_rec(x) for x in "ABCDE"]
    out = B.safe_components([("A", "B", 14.0), ("B", "C", 13.0),
                             ("C", "D", 12.1), ("D", "E", 15.0)],
                            records, max_size=4)
    reviewed = {i for c in out["review"] for i in c["ids"]}
    assert reviewed == set("ABCDE")
    assert all(c["reasons"] for c in out["review"])


def test_singletons_are_not_components():
    out = B.safe_components([], [_rec("Z")])
    assert out["merge"] == [] and out["review"] == []
