"""Tests for probabilistic matching and the accounting of disclosures.

The matching tests are about the middle band. Fellegi-Sunter's real
contribution is clerical review, and a system that collapses it into a binary is
choosing which error to make silently -- where one of the two errors merges two
patients' charts.
"""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import disclosures as D
import mpi


A = {"id": "1", "last_name": "Oyelaran", "first_name": "Adaeze",
     "birth_date": "1972-04-19", "sex": "F", "postal_code": "02139",
     "ssn_last4": "4471"}


# --------------------------------------------------------------------------
# the weighting
# --------------------------------------------------------------------------

def test_identical_records_score_high_and_link():
    m = mpi.Matcher()
    r = m.classify(A, dict(A, id="2"))
    assert r["decision"] == "link"
    assert r["score"] > m.upper


def test_unrelated_records_score_low_and_do_not_link():
    m = mpi.Matcher()
    other = {"id": "3", "last_name": "Smith", "first_name": "John",
             "birth_date": "1955-11-02", "sex": "M", "postal_code": "94110",
             "ssn_last4": "0001"}
    r = m.classify(A, other)
    assert r["decision"] == "non-link"


def test_a_rare_surname_agreement_outweighs_a_common_one():
    """The property a similarity score cannot express: how SURPRISING an
    agreement is, which is a fact about the population and not about the
    comparison."""
    population = ([{"last_name": "Smith"}] * 400
                  + [{"last_name": "Oyelaran"}] * 2)
    m = mpi.Matcher(reference=population)
    rare = m.score({"last_name": "Oyelaran"}, {"last_name": "Oyelaran"})
    common = m.score({"last_name": "Smith"}, {"last_name": "Smith"})
    assert rare["score"] > common["score"]


def test_sex_agreement_is_worth_almost_nothing():
    """u near 0.5 means agreement happens half the time by chance. A field that
    matches perfectly can still carry no information."""
    m = mpi.Matcher()
    s = m.score({"sex": "F"}, {"sex": "F"})
    assert 0 < s["score"] < 1.2                # about one bit


def test_a_missing_field_contributes_zero_not_a_penalty():
    """A blank field is an absence of evidence. Scoring it as disagreement
    punishes incomplete records, which are exactly the ones an MPI most needs
    to match."""
    m = mpi.Matcher()
    with_blank = m.score(dict(A, postal_code=None), dict(A, id="2"))
    field = next(f for f in with_blank["fields"] if f["field"] == "postal_code")
    assert field["outcome"] == "missing" and field["weight"] == 0.0


def test_a_disagreement_carries_negative_weight():
    m = mpi.Matcher()
    s = m.score(A, dict(A, id="2", birth_date="1980-01-01"))
    field = next(f for f in s["fields"] if f["field"] == "birth_date")
    assert field["outcome"] == "disagree" and field["weight"] < 0


def test_an_unseen_value_is_not_treated_as_infinitely_rare():
    """Otherwise a single typo becomes the strongest evidence in the
    comparison."""
    m = mpi.Matcher(reference=[{"last_name": "Smith"}] * 100)
    u = m._u_for("last_name", "Zzzqqx")
    assert u > 0
    s = m.score({"last_name": "Zzzqqx"}, {"last_name": "Zzzqqx"})
    assert s["score"] < 30                    # bounded, not astronomical


def test_normalisation_ignores_case_and_punctuation():
    m = mpi.Matcher()
    s = m.score({"last_name": "O'Brien"}, {"last_name": "obrien"})
    assert next(f for f in s["fields"]
                if f["field"] == "last_name")["outcome"] == "agree"


# --------------------------------------------------------------------------
# the middle band
# --------------------------------------------------------------------------

def test_a_borderline_pair_goes_to_clerical_review():
    """THE POINT OF THE MODULE. Refused rather than resolved."""
    # Measured rather than guessed at: with the DEFAULT thresholds this pair
    # scores 10.05 bits, between the auto-non-link bar of 2 and the auto-link
    # bar of 12. Nickname, moved house, mistyped SSN -- the ordinary shape of a
    # pair that is probably the same person and is not certainly one.
    m = mpi.Matcher()
    r = m.classify(A, dict(A, id="2", first_name="Ada", postal_code="02140",
                           ssn_last4="9999"))
    assert r["decision"] == "clerical-review"
    assert m.lower < r["score"] < m.upper
    assert "patient-safety event" in r["why"]


def test_the_thresholds_are_asymmetric_by_default():
    """A false link merges two patients' charts and is hard to unpick; a false
    non-link fragments one chart. Both harmful, the first worse."""
    m = mpi.Matcher()
    assert m.upper > m.lower
    assert m.upper - m.lower > 5


def test_the_review_queue_holds_only_the_undecided():
    records = [A,
               dict(A, id="2", first_name="Ada", postal_code="02140",
                    ssn_last4="9999"),
               {"id": "3", "last_name": "Oyelaran", "first_name": "Zed",
                "birth_date": "1972-04-19", "sex": "M", "postal_code": "99999",
                "ssn_last4": "0000"}]
    m = mpi.Matcher()
    q = mpi.review_queue(m, records)
    assert q, "no pair landed in the grey band; the test proves nothing"
    assert all(r["score"] < m.upper for r in q)
    assert all(r["score"] > m.lower for r in q)


def test_the_queue_is_worst_first():
    records = [A, dict(A, id="2", first_name="Ada"),
               dict(A, id="3", first_name="Ada", postal_code="99999")]
    m = mpi.Matcher(upper=40.0, lower=-40.0)
    q = mpi.review_queue(m, records)
    assert q == sorted(q, key=lambda r: -r["score"])


# --------------------------------------------------------------------------
# blocking
# --------------------------------------------------------------------------

def test_blocking_reduces_the_comparison_count():
    records = [dict(A, id=str(i), last_name=f"Name{i % 7}",
                    birth_date=f"19{60 + i % 5}-01-01") for i in range(60)]
    m = mpi.Matcher()
    pairs = m.candidate_pairs(records)
    assert len(pairs) < 60 * 59 / 2


def test_a_typo_in_the_blocking_key_makes_the_pair_invisible():
    """BLOCKING RECALL IS THE CEILING ON MATCHING RECALL. No scoring
    improvement can recover a pair the blocking never proposed, which is why
    real MPIs run several independent passes and this runs one."""
    a = dict(A, id="1", last_name="Oyelaran")
    b = dict(A, id="2", last_name="Pyelaran")      # typo in the first letter
    m = mpi.Matcher()
    pairs = m.candidate_pairs([a, b])
    assert pairs == []
    # ...and the pair would have scored as a link had it been compared
    assert m.classify(a, b)["score"] > m.lower


# --------------------------------------------------------------------------
# accounting of disclosures
# --------------------------------------------------------------------------

@pytest.fixture
def con():
    c = sqlite3.connect(":memory:", isolation_level=None)
    return D.init(c)


def test_treatment_is_excluded_from_the_accounting(con):
    """A clinician reading a chart to treat the patient is not accountable to
    them for having done so."""
    out = D.record(con, patient_id="p1", purpose="treatment",
                   recipient="Dr Adeyemi", description="chart review")
    assert out["accountable"] is False
    assert D.accounting(con, "p1")["n_accountable"] == 0


def test_a_public_health_report_is_accountable(con):
    out = D.record(con, patient_id="p1", purpose="public-health",
                   recipient="State Dept of Health",
                   description="communicable disease report")
    assert out["accountable"] is True
    acc = D.accounting(con, "p1")
    assert acc["n_accountable"] == 1
    assert acc["disclosures"][0]["recipient"] == "State Dept of Health"


def test_a_disclosure_without_a_purpose_is_refused(con):
    """Purpose of use cannot be inferred from a read, which is exactly why the
    accounting is a separate artefact rather than a report over the audit
    log."""
    with pytest.raises(D.PurposeRequired) as e:
        D.record(con, patient_id="p1", purpose="", recipient="x",
                 description="y")
    assert "separate artefact" in str(e.value)


def test_an_unknown_purpose_is_refused_not_defaulted(con):
    """An unclassified purpose defaulted to excluded is a disclosure the
    patient will never be told about."""
    with pytest.raises(D.UnknownPurpose):
        D.record(con, patient_id="p1", purpose="because-i-felt-like-it",
                 recipient="x", description="y")


def test_the_accounting_states_what_it_excludes(con):
    """A list headed only 'disclosures' invites the reader to conclude it is
    every time their record was touched, and it is deliberately not that."""
    D.record(con, patient_id="p1", purpose="treatment", recipient="a",
             description="b")
    acc = D.accounting(con, "p1")
    assert "DELIBERATELY EXCLUDES" in acc["scope"]
    assert acc["n_excluded_from_this_accounting"] == 1


def test_the_six_year_lookback_is_enforced(con):
    D.record(con, patient_id="p1", purpose="law-enforcement", recipient="a",
             description="old", disclosed_at="2010-01-01")
    D.record(con, patient_id="p1", purpose="law-enforcement", recipient="b",
             description="recent", disclosed_at="2024-01-01")
    acc = D.accounting(con, "p1", as_of="2025-01-01")
    assert acc["n_accountable"] == 1
    assert acc["disclosures"][0]["description"] == "recent"


def test_disclosures_to_the_individual_are_excluded(con):
    assert D.record(con, patient_id="p1", purpose="to-individual",
                    recipient="the patient",
                    description="record request")["accountable"] is False


def test_an_authorised_disclosure_is_excluded(con):
    assert D.record(con, patient_id="p1", purpose="authorised",
                    recipient="employer",
                    description="signed release")["accountable"] is False


def test_research_without_authorisation_is_accountable(con):
    assert D.record(con, patient_id="p1", purpose="research",
                    recipient="University",
                    description="retrospective cohort")["accountable"] is True


def test_the_accounting_is_per_patient(con):
    D.record(con, patient_id="p1", purpose="judicial", recipient="court",
             description="subpoena")
    D.record(con, patient_id="p2", purpose="judicial", recipient="court",
             description="subpoena")
    assert D.accounting(con, "p1")["n_accountable"] == 1


def test_the_summary_separates_accountable_from_excluded(con):
    D.record(con, patient_id="p1", purpose="treatment", recipient="a",
             description="b")
    D.record(con, patient_id="p1", purpose="coroner", recipient="ME",
             description="cause of death")
    rows = {r["purpose"]: r["accountable"] for r in D.summary(con)}
    assert rows["treatment"] is False and rows["coroner"] is True
