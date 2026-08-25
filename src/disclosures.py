"""HIPAA accounting of disclosures -- a narrower artefact than the audit log.

WHAT THE README SAID, AND WHY IT WAS RIGHT TO SAY IT
------------------------------------------------------
"The audit log answers 'who viewed patient X', which is the operational
question; a HIPAA accounting of disclosures is a narrower and different artefact
(it covers disclosures *outside* treatment, payment and operations), and knowing
that boundary exists is not the same as having implemented it."

THE DISTINCTION IS THE WHOLE FILE
----------------------------------
The audit log records ACCESS: every read, by anyone, for any reason. That is
what a security team needs and what an insider-threat investigation runs on.

An accounting of disclosures is a PATIENT'S RIGHT (45 CFR 164.528). On request,
a covered entity must give the individual a list of disclosures of their PHI --
and the list deliberately EXCLUDES the overwhelming majority of access:

    EXCLUDED  treatment, payment, and health care operations (TPO). A clinician
              reading a chart to treat the patient is not accountable to them
              for having done so.
    EXCLUDED  disclosures to the individual themselves, incidental disclosures,
              those made under an authorisation the patient signed, and those
              in a limited data set.
    INCLUDED  public health reporting, law enforcement, judicial process,
              research without authorisation, coroners, organ procurement,
              workers' compensation, and disclosures required by other law.

So the accounting is a SMALL, SPECIFIC subset of the audit log, and building it
by filtering the audit log is only possible if the log records WHY each access
happened. It does not by default -- purpose of use is not something a read can
infer, which is exactly why this is a separate artefact rather than a report.

WHAT THAT MEANS IN PRACTICE
----------------------------
`record()` requires a `purpose` and refuses without one. A disclosure whose
purpose is unknown cannot be classified, and a system that guesses TPO for
unclassified disclosures will under-report -- which is the direction that
breaches the patient's right silently.

The six-year lookback is enforced, and the accounting states the boundary of
what it covers rather than presenting itself as complete.

WHAT THIS IS NOT
----------------
No integration with the audit log (they answer different questions and the log
has no purpose-of-use field), no request workflow, no 60-day response clock, no
handling of the research-disclosure exception that allows a summary for 50+
records, no business-associate accounting, and no patient-facing rendering.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

# 45 CFR 164.528(a)(1). Purposes that are EXCLUDED from the accounting.
TPO = {"treatment", "payment", "operations"}
OTHER_EXCLUSIONS = {
    "to-individual": "disclosure to the individual themselves",
    "authorised": "made under an authorisation signed by the individual",
    "incidental": "incidental to a permitted use",
    "limited-data-set": "part of a limited data set under a data use agreement",
    "facility-directory": "facility directory, to which the individual did not object",
    "notification": "to persons involved in care, or for notification",
}

# Purposes that MUST appear in the accounting.
ACCOUNTABLE = {
    "public-health": "public health activities",
    "law-enforcement": "law enforcement purposes",
    "judicial": "judicial or administrative proceedings",
    "research": "research without individual authorisation",
    "coroner": "coroner or medical examiner",
    "organ-procurement": "cadaveric organ, eye or tissue donation",
    "workers-comp": "workers' compensation",
    "required-by-law": "required by law",
    "abuse-neglect": "victims of abuse, neglect or domestic violence",
    "health-oversight": "health oversight activities",
}

LOOKBACK_YEARS = 6


class PurposeRequired(ValueError):
    """Raised when a disclosure is recorded without a purpose.

    Deliberately fatal. A disclosure whose purpose is unknown cannot be
    classified, and defaulting it to TPO would silently under-report -- which
    is the direction that breaches the patient's right without anyone noticing.
    """


class UnknownPurpose(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosure (
    disclosure_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id     TEXT NOT NULL,
    disclosed_at   TEXT NOT NULL,
    purpose        TEXT NOT NULL,
    recipient      TEXT NOT NULL,
    recipient_address TEXT,
    description    TEXT NOT NULL,
    accountable    INTEGER NOT NULL,
    basis          TEXT,
    -- THE RESEARCH PROTOCOL GETS ITS OWN COLUMN.
    --
    -- It used to be squeezed into `basis`, which already holds the LEGAL
    -- basis and is auto-filled from the purpose classification when the
    -- caller supplies nothing. So `basis` was doing two jobs, and the
    -- 164.528(b)(4) summary grouped on it -- which meant sixty research
    -- disclosures with no protocol recorded all shared the auto-filled
    -- string "research is accountable..." and were summarised together
    -- under it, as if they were one protocol.
    --
    -- That is the summary exception firing when it does not apply, which
    -- replaces an itemisation the individual is entitled to with a summary
    -- they are not obliged to accept.
    protocol       TEXT
);
"""


def init(con):
    con.executescript(SCHEMA)
    return con


def classify(purpose):
    """Is this purpose accountable to the patient?"""
    p = (purpose or "").strip().lower()
    if not p:
        raise PurposeRequired(
            "a disclosure must record WHY it happened. Purpose of use cannot "
            "be inferred from a read, which is why the accounting is a "
            "separate artefact from the audit log rather than a report over "
            "it. Defaulting to TPO would under-report and breach the "
            "individual's right silently.")
    if p in TPO:
        return False, f"excluded: {p} is TPO under 45 CFR 164.528(a)(1)(i)"
    if p in OTHER_EXCLUSIONS:
        return False, f"excluded: {OTHER_EXCLUSIONS[p]}"
    if p in ACCOUNTABLE:
        return True, ACCOUNTABLE[p]
    raise UnknownPurpose(
        f"unknown purpose {purpose!r}. Refused rather than defaulted: an "
        f"unclassified purpose defaulted to excluded is a disclosure the "
        f"patient will never be told about. Known: "
        f"{sorted(TPO | set(OTHER_EXCLUSIONS) | set(ACCOUNTABLE))}")


def record(con, *, patient_id, purpose, recipient, description,
           disclosed_at=None, recipient_address=None, basis=None,
           protocol=None):
    """Record a disclosure.

    `basis` is the LEGAL basis and is auto-filled from the purpose when the
    caller gives none. `protocol` is the research protocol and is NEVER
    auto-filled -- a research disclosure with no protocol recorded genuinely
    has none, and the 164.528(b)(4) summary must not group by a placeholder.
    """
    accountable, reason = classify(purpose)
    when = disclosed_at or date.today().isoformat()
    con.execute(
        "INSERT INTO disclosure (patient_id, disclosed_at, purpose, recipient, "
        "recipient_address, description, accountable, basis, protocol) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (patient_id, str(when), purpose.lower(), recipient, recipient_address,
         description, int(accountable), basis or reason, protocol))
    return {"accountable": accountable, "reason": reason}


def accounting(con, patient_id, as_of=None, lookback_years=LOOKBACK_YEARS):
    """The list the individual is entitled to. Accountable disclosures only.

    Six-year lookback per 164.528(a)(1). The result carries an explicit
    statement of what it EXCLUDES, because a list headed only "disclosures"
    invites the reader to conclude it is every time their record was touched --
    and it is deliberately not that.
    """
    as_of = as_of or date.today().isoformat()
    cutoff = (datetime.fromisoformat(str(as_of))
              - timedelta(days=365 * lookback_years)).date().isoformat()
    rows = con.execute(
        "SELECT disclosed_at, purpose, recipient, recipient_address, "
        "description, basis, protocol FROM disclosure WHERE patient_id=? AND "
        "accountable=1 AND disclosed_at >= ? AND disclosed_at <= ? "
        "ORDER BY disclosed_at", (patient_id, cutoff, str(as_of))).fetchall()
    excluded = con.execute(
        "SELECT COUNT(*) FROM disclosure WHERE patient_id=? AND accountable=0 "
        "AND disclosed_at >= ? AND disclosed_at <= ?",
        (patient_id, cutoff, str(as_of))).fetchone()[0]
    return {
        "patient_id": patient_id,
        "period": {"from": cutoff, "to": str(as_of),
                   "years": lookback_years},
        "disclosures": [
            {"date": r[0], "purpose": r[1], "recipient": r[2],
             "recipient_address": r[3], "description": r[4], "basis": r[5],
             "protocol": r[6]}
            for r in rows],
        "n_accountable": len(rows),
        "n_excluded_from_this_accounting": excluded,
        "scope": (
            "This accounting covers disclosures of protected health "
            "information that are accountable under 45 CFR 164.528. It "
            "DELIBERATELY EXCLUDES disclosures for treatment, payment and "
            "health care operations, disclosures to you, incidental "
            "disclosures, and those made under an authorisation you signed. "
            "It is therefore not a record of every time your information was "
            "accessed -- that is a different artefact, and your provider's "
            "access log is where it lives."),
    }


def summary(con):
    rows = con.execute(
        "SELECT purpose, accountable, COUNT(*) FROM disclosure "
        "GROUP BY purpose, accountable ORDER BY COUNT(*) DESC").fetchall()
    return [{"purpose": r[0], "accountable": bool(r[1]), "n": r[2]}
            for r in rows]
