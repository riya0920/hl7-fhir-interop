"""The request workflow around an accounting of disclosures.

`disclosures.accounting()` produces the list. The right in 45 CFR 164.528 is
not a list, it is a PROCESS with deadlines, limits and exceptions -- and an
entity that can produce a perfect list and cannot show it responded in time has
still failed.
"""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import disclosure_requests as DR
import disclosures as D


@pytest.fixture
def cons():
    return (D.init(sqlite3.connect(":memory:")),
            DR.init(sqlite3.connect(":memory:")))


# ------------------------------------------------------------- the clock
def test_the_due_date_is_computed_when_the_request_arrives(cons):
    """A deadline that has to be derived on demand is a deadline nobody is
    watching."""
    _dc, rc = cons
    out = DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    assert out["due_on"] == "2024-07-31"          # 60 days


def test_an_overdue_request_is_findable(cons):
    _dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-01-01")
    late = DR.overdue(rc, as_of="2024-04-01")
    assert len(late) == 1 and late[0]["days_overdue"] == 31


def test_a_single_extension_is_permitted(cons):
    _dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    out = DR.extend(rc, "R1", reason="records held off-site")
    assert out["due_on"] == "2024-08-30"          # +30


def test_a_second_extension_is_refused(cons):
    """164.528(c)(1) permits one, and no more."""
    _dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    DR.extend(rc, "R1", reason="off-site")
    with pytest.raises(DR.RequestError) as exc:
        DR.extend(rc, "R1", reason="still off-site")
    assert "already been extended" in str(exc.value)


def test_an_extension_without_a_reason_is_refused(cons):
    """Written notice with a reason and a date is required. An extension with
    no reason recorded leaves nothing to notify the individual of."""
    _dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    with pytest.raises(DR.RequestError):
        DR.extend(rc, "R1", reason="   ")


def test_responding_late_is_recorded_as_late(cons):
    dc, rc = cons
    D.record(dc, patient_id="P1", purpose="public-health", recipient="DoH",
             description="x", disclosed_at="2024-05-01")
    DR.receive(rc, "R1", "P1", received_on="2024-01-01")
    out = DR.respond(rc, "R1", dc, as_of="2024-06-01")
    assert out["on_time"] is False


def test_answering_twice_is_refused(cons):
    dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    DR.respond(rc, "R1", dc, as_of="2024-06-10")
    with pytest.raises(DR.RequestError):
        DR.respond(rc, "R1", dc, as_of="2024-06-11")


# --------------------------------------------------- the research exception
def _research(dc, n, protocol, patient="P1"):
    for i in range(n):
        D.record(dc, patient_id=patient, purpose="research",
                 recipient="Uni Lab", description="cohort extract",
                 disclosed_at="2024-03-%02d" % ((i % 28) + 1),
                 protocol=protocol)


def test_fifty_or_more_under_one_protocol_may_be_summarised(cons):
    dc, _rc = cons
    _research(dc, 60, "PROTOCOL-A")
    rows = D.accounting(dc, "P1", as_of="2024-06-01")["disclosures"]
    grouped = DR.research_summary(rows)
    assert len(grouped["research_summaries"]) == 1
    assert grouped["research_summaries"][0]["n_disclosures"] == 60
    assert grouped["itemised"] == []


def test_the_threshold_is_per_protocol_not_per_request(cons):
    """THE DETAIL MOST EASILY GOT WRONG.

    Two protocols of 30 records each do not qualify. Adding them to 60 would
    replace a required itemisation with a summary the individual is not obliged
    to accept.
    """
    dc, _rc = cons
    _research(dc, 30, "PROTOCOL-B")
    _research(dc, 30, "PROTOCOL-C")
    rows = D.accounting(dc, "P1", as_of="2024-06-01")["disclosures"]
    grouped = DR.research_summary(rows)
    assert grouped["research_summaries"] == []
    assert len(grouped["itemised"]) == 60


def test_a_summary_carries_the_date_range(cons):
    """A summary with no date range is not a summary of anything.

    A first version read `disclosed_at` where `accounting()` names the column
    `date`, and produced "PROTOCOL-A, 60 disclosures, None..None" -- which
    looks like a formatting glitch rather than a missing fact the individual is
    entitled to.
    """
    dc, _rc = cons
    _research(dc, 60, "PROTOCOL-A")
    rows = D.accounting(dc, "P1", as_of="2024-06-01")["disclosures"]
    summary = DR.research_summary(rows)["research_summaries"][0]
    assert summary["first"] and summary["last"]
    assert summary["first"] <= summary["last"]
    assert summary["recipients"] == ["Uni Lab"]


def test_research_with_no_protocol_stays_itemised(cons):
    """There is nothing to summarise it under, so it is not quietly folded
    into an "other" bucket."""
    dc, _rc = cons
    for i in range(60):
        D.record(dc, patient_id="P1", purpose="research", recipient="Uni",
                 description="e", disclosed_at="2024-03-01")
    rows = D.accounting(dc, "P1", as_of="2024-06-01")["disclosures"]
    grouped = DR.research_summary(rows)
    assert grouped["research_summaries"] == []
    assert len(grouped["itemised"]) == 60


def test_non_research_is_never_summarised(cons):
    dc, _rc = cons
    for i in range(60):
        D.record(dc, patient_id="P1", purpose="public-health", recipient="DoH",
                 description="e", disclosed_at="2024-03-01")
    rows = D.accounting(dc, "P1", as_of="2024-06-01")["disclosures"]
    grouped = DR.research_summary(rows)
    assert grouped["research_summaries"] == []
    assert len(grouped["itemised"]) == 60


# ------------------------------------------------------------------- fees
def test_the_first_accounting_in_twelve_months_is_free(cons):
    """Getting this backwards is a straightforward violation -- and easy to
    get backwards, because "charge unless told otherwise" is the natural
    implementation and is exactly wrong."""
    _dc, rc = cons
    allowed, reason = DR.fee_allowed(rc, "P1", as_of="2024-06-01")
    assert allowed is False
    assert "no charge" in reason


def test_charging_for_the_first_one_is_refused(cons):
    dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    with pytest.raises(DR.RequestError) as exc:
        DR.respond(rc, "R1", dc, as_of="2024-06-10", charge_fee=True)
    assert "refusing to charge" in str(exc.value)


def test_a_fee_becomes_permissible_after_twelve_months(cons):
    dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2023-01-01")
    DR.respond(rc, "R1", dc, as_of="2023-01-10")
    allowed, _reason = DR.fee_allowed(rc, "P1", as_of="2024-06-01")
    assert allowed is True


# --------------------------------------------------- business associates
def test_a_business_associate_that_never_reported_is_flagged():
    con = DR.init_business_associates(sqlite3.connect(":memory:"))
    DR.register_business_associate(con, "BA-1", "Transcription Co", 90)
    gaps = DR.business_associate_gaps(con, as_of="2024-06-01")
    assert len(gaps) == 1 and gaps[0]["last_reported_on"] is None


def test_a_business_associate_reporting_on_time_is_not_flagged():
    con = DR.init_business_associates(sqlite3.connect(":memory:"))
    DR.register_business_associate(con, "BA-2", "Billing Co", 90)
    DR.business_associate_reported(con, "BA-2", on="2024-05-01")
    assert DR.business_associate_gaps(con, as_of="2024-06-01") == []


def test_the_response_carries_completeness_caveats(cons):
    """AN ACCOUNTING ISSUED WHILE A BA HAS NOT REPORTED IS NOT NECESSARILY
    WRONG, BUT IT IS NOT KNOWN TO BE RIGHT.

    Kept separate from `excludes`: an exclusion is something deliberately left
    out, a BA gap is something that may be missing without anyone knowing.
    """
    dc, rc = cons
    bc = DR.init_business_associates(sqlite3.connect(":memory:"))
    DR.register_business_associate(bc, "BA-1", "Transcription Co", 90)
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    out = DR.respond(rc, "R1", dc, as_of="2024-06-10", ba_con=bc)
    assert out["completeness_caveats"]
    assert out["completeness_caveats"][0]["ba_id"] == "BA-1"


def test_no_ba_registry_means_no_caveats(cons):
    """Absence of a registry is not a claim of completeness -- it just means
    this call was not given one."""
    dc, rc = cons
    DR.receive(rc, "R1", "P1", received_on="2024-06-01")
    out = DR.respond(rc, "R1", dc, as_of="2024-06-10")
    assert out["completeness_caveats"] == []
