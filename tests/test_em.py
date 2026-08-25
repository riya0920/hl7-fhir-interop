"""EM estimation of the Fellegi-Sunter parameters, and the threshold trap.

The gap list said EM was absent. It is here now, and building it surfaced a
mistake that is easy to make and hard to see: **re-estimating m and u
invalidates the thresholds**, because a Fellegi-Sunter threshold is a number of
bits of log-likelihood ratio and that ratio is computed from m and u.

Nothing here needs a reference library.
"""

import os
import random
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import em
import mpi
import run_em as R

FIELDS = R.FIELDS


def _synthetic_vectors(m, u, p, n=6000, seed=7):
    rng = random.Random(seed)
    return [tuple(rng.random() < (m if rng_is_match else u)[f]
                  for f in FIELDS)
            for rng_is_match in (rng.random() < p for _ in range(n))]


# ------------------------------------------------------- plant and recover
@pytest.fixture(scope="module")
def recovered():
    return R.plant_and_recover()


def test_em_recovers_planted_parameters_without_labels(recovered):
    """The whole claim. Parameters are planted, vectors generated from them,
    labels thrown away, and EM asked to get them back."""
    assert recovered["fit"]["converged"]
    assert recovered["worst_error"] < 0.05


def test_it_recovers_the_match_prior_too(recovered):
    assert recovered["fit"]["p"] == pytest.approx(recovered["true_p"],
                                                  abs=0.03)


def test_m_exceeds_u_on_every_field(recovered):
    """Agreement must be evidence FOR a match. If this inverts, the label
    switch went undetected and the matcher is scoring backwards."""
    fit = recovered["fit"]
    for f in FIELDS:
        assert fit["m"][f] > fit["u"][f]


# --------------------------------------------------------- label switching
def test_a_backwards_start_still_lands_the_right_way_round():
    """LABEL SWITCHING IS THE TRAP.

    Nothing in the likelihood distinguishes the two latent classes -- swapping
    them and their parameters gives an IDENTICAL fit. Roughly half of all runs
    would otherwise return m and u inverted, and the matcher would treat
    agreement as evidence against a match.
    """
    ref = R.plant_and_recover()
    vectors = _synthetic_vectors(ref["true_m"], ref["true_u"], ref["true_p"])
    backwards = em.fit(vectors, FIELDS, seed_m=0.1, seed_u=0.9, init_p=0.9)
    assert backwards["label_swapped"] is True
    for f in FIELDS:
        assert backwards["m"][f] > backwards["u"][f]


def test_the_swap_flag_is_reported_not_hidden():
    """A silent correction is a correction nobody can audit."""
    ref = R.plant_and_recover()
    vectors = _synthetic_vectors(ref["true_m"], ref["true_u"], ref["true_p"])
    forward = em.fit(vectors, FIELDS)
    assert "label_swapped" in forward


# ------------------------------------------------------------- degeneracy
def test_a_constant_field_is_caught_by_sanity():
    """A field that always agrees drives m to 1 and log(m/u) to infinity, so
    one field silently becomes the whole score."""
    ref = R.plant_and_recover()
    vectors = _synthetic_vectors(ref["true_m"], ref["true_u"], ref["true_p"])
    constant = [g[:3] + (True,) + g[4:] for g in vectors]
    problems = em.sanity(em.fit(constant, FIELDS), FIELDS)
    assert any("sex" in p for p in problems)


def test_sanity_does_not_fire_on_a_good_fit(recovered):
    """A CHECK THAT CRIES WOLF TRAINS PEOPLE TO IGNORE IT.

    The first version flagged any u below 10*EPS and duly fired on
    `birth_date`, whose true u really is about 0.001 -- agreement on a full
    date of birth between two random people IS that rare, and that is the whole
    reason the field carries weight. It now tests for being AT the clamp.
    """
    assert em.sanity(recovered["fit"], FIELDS) == []


def test_parameters_never_reach_zero_or_one(recovered):
    fit = recovered["fit"]
    for f in FIELDS:
        assert 0.0 < fit["u"][f] < fit["m"][f] < 1.0


# ---------------------------------------------------------- missing values
def test_missing_is_not_counted_as_disagreement():
    """A blank field is an absence of evidence. Counting it as disagreement
    punishes incomplete records, which are exactly the ones an MPI most needs
    to match."""
    a = {"last_name": "smith", "first_name": "mary", "birth_date": "1970-01-01",
         "sex": "F", "postal_code": None}
    b = dict(a, postal_code="12345")
    vec = em.comparison_vectors([(a, b)], FIELDS)[0]
    assert vec[FIELDS.index("postal_code")] is None


def test_a_missing_field_contributes_no_weight():
    fit = R.plant_and_recover()["fit"]
    full = (True, True, True, True, True)
    partial = (True, True, True, True, None)
    w_full = em.pair_weight(full, fit["m"], fit["u"], FIELDS)
    w_partial = em.pair_weight(partial, fit["m"], fit["u"], FIELDS)
    assert w_partial < w_full          # less evidence, not negative evidence
    assert w_partial > 0


# ------------------------------------------------------------- thresholds
@pytest.fixture(scope="module")
def comparison():
    return R.compare()


def test_keeping_the_old_thresholds_is_not_a_neutral_choice(comparison):
    """CORRECTED -- for the second time this session, which is the lesson.

    A first version asserted that keeping the old thresholds LOSES recall. It
    did, by 20 points, on a fixture with fourteen surnames. Making the name
    pool realistic changed the population, and on the new one the old
    thresholds happen to do slightly BETTER than the defaults, so the
    assertion failed.

    The direction was never the property. The property is that a
    Fellegi-Sunter threshold is a number of BITS of log-likelihood ratio, and
    that ratio is computed from m and u -- so re-estimating the parameters
    moves every score and the old cut-off lands somewhere else on the curve.
    WHICH WAY it lands is a fact about the data, not about the method.

    So what is asserted is that it MOVES, not which way.
    """
    kept = comparison["kept_thresholds"]["recall"]
    default = comparison["default"]["recall"]
    assert abs(kept - default) > 0.01, (
        "if re-estimating m and u changed nothing at all, either EM is not "
        "running or the defaults were already the fitted values")


def test_deriving_the_thresholds_from_the_fit_beats_both_alternatives(
        comparison):
    """THE ROBUST CLAIM -- it held on both fixtures.

    The point of Fellegi-Sunter is that the operating point is CHOSEN to bound
    the two error rates rather than hard-coded. Doing that gives the best
    recall of the three arms on either population, unlike the direction of the
    old-threshold effect, which flipped when the fixture changed.
    """
    assert comparison["tuned"]["recall"] >= comparison["default"]["recall"]
    assert (comparison["tuned"]["recall"]
            >= comparison["kept_thresholds"]["recall"])


def test_the_recall_gain_does_not_cost_much_precision(comparison):
    """A recall gain bought with a collapse in precision would be worse than
    useless -- a false link is a patient-safety event."""
    assert comparison["tuned"]["precision"] > 0.90


def test_the_upper_threshold_is_never_below_the_lower(comparison):
    """A degenerate fit can invert them, and crossed thresholds would silently
    link everything in between."""
    th = comparison["thresholds"]
    assert th["upper"] >= th["lower"]


def test_tightening_the_false_link_rate_raises_the_bar():
    """The error rates are the knob, and it has to actually turn."""
    records = R.build_population(n_people=400, seed=5)
    pairs = list(mpi.Matcher(fields=FIELDS).candidate_pairs(records))
    vectors = em.comparison_vectors(pairs, FIELDS)
    fit = em.fit(vectors, FIELDS)
    loose = em.thresholds_for(fit, vectors, FIELDS, false_link_rate=0.10)
    tight = em.thresholds_for(fit, vectors, FIELDS, false_link_rate=0.001)
    assert tight["upper"] >= loose["upper"]


def test_em_never_sees_the_labels():
    """The ground-truth `person` field exists only to score the outcome. If it
    leaked into the fit, the whole exercise would be circular.

    Checked BEHAVIOURALLY rather than by grepping the source. A first version
    searched `em`'s source for the string "person" and failed on the phrase
    "the same person" in a docstring -- a textual check that can be defeated by
    a rename and tripped by prose. Stripping the labels and requiring an
    identical fit is the claim that actually matters.
    """
    records = R.build_population(n_people=400, seed=5)
    pairs = list(mpi.Matcher(fields=FIELDS).candidate_pairs(records))

    with_labels = em.fit_pairs(pairs, FIELDS)
    stripped = [({k: v for k, v in a.items() if k != "person"},
                 {k: v for k, v in b.items() if k != "person"})
                for a, b in pairs]
    without_labels = em.fit_pairs(stripped, FIELDS)

    for f in FIELDS:
        assert with_labels["m"][f] == pytest.approx(without_labels["m"][f])
        assert with_labels["u"][f] == pytest.approx(without_labels["u"][f])
    assert with_labels["p"] == pytest.approx(without_labels["p"])
