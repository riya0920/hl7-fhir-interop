"""The REQUEST workflow around an accounting of disclosures.

WHY THE ACCOUNTING ALONE IS NOT THE OBLIGATION
------------------------------------------------
`disclosures.accounting()` produces the list an individual is entitled to. The
right in 45 CFR 164.528 is not a list, it is a PROCESS with deadlines, limits
and exceptions -- and a covered entity that can produce a perfect list and
cannot show it responded in time has still failed.

Four things the list does not model, all of them consequential:

1. THE 60-DAY CLOCK. 164.528(c)(1) gives 60 days from receipt, with ONE
   extension of up to 30 days, and the extension must be notified in writing
   with a reason and a date. A clock nobody is tracking is a deadline nobody
   meets, so a request carries its due date from the moment it is logged.

2. THE RESEARCH SUMMARY EXCEPTION. 164.528(b)(4) -- for research disclosures
   of 50 OR MORE records, the entity may give a SUMMARY of the protocols
   instead of listing every disclosure. This is not a convenience: listing
   them individually can be thousands of near-identical rows that bury the
   handful of disclosures the individual would actually care about.

   The 50 threshold is per RESEARCH PROTOCOL, not per request, which is the
   detail most easily got wrong -- two protocols of 30 records each do not
   qualify, and treating them as 60 would replace a required itemisation with
   a summary the individual is not obliged to accept.

3. THE FIRST ONE IS FREE. 164.528(c)(2) -- one accounting per twelve months at
   no charge; a fee may be charged for further ones only after notifying the
   individual and giving them a chance to withdraw. Charging for the first is
   a straightforward violation.

4. BUSINESS ASSOCIATES. Disclosures made by a business associate on the
   entity's behalf are the ENTITY's to account for. If the accounting only
   covers what this system did, it is incomplete by construction -- and
   incomplete in a direction nobody notices, because the list still looks like
   a list. `business_associate_gaps` reports any BA overdue to report, and
   `respond` carries that into the response: an accounting issued while a BA
   has not reported is not necessarily wrong, but it is not KNOWN to be right,
   and the individual is entitled to that distinction.

WHAT THIS IS NOT
----------------
There is no identity proofing, no delivery, no fee schedule, no appeal path,
and no notice-of-privacy-practices linkage. This models the CLOCK and the
EXCEPTIONS, which are the parts that silently go wrong.
"""

from __future__ import annotations

from datetime import date, timedelta

import disclosures

RESPONSE_DAYS = 60          # 164.528(c)(1)
EXTENSION_DAYS = 30         # one extension, in writing, with a reason
FREE_PERIOD_DAYS = 365      # 164.528(c)(2): one free accounting per 12 months
RESEARCH_SUMMARY_MIN = 50   # 164.528(b)(4): 50 OR MORE, per protocol

SCHEMA = """
CREATE TABLE IF NOT EXISTS disclosure_request (
    request_id     TEXT PRIMARY KEY,
    patient_id     TEXT NOT NULL,
    received_on    TEXT NOT NULL,
    due_on         TEXT NOT NULL,
    extended       INTEGER NOT NULL DEFAULT 0,
    extension_reason TEXT,
    extension_notified_on TEXT,
    responded_on   TEXT,
    fee_charged    INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'open'
);
"""


class RequestError(ValueError):
    pass


def _d(value):
    return date.fromisoformat(str(value)[:10]) if not isinstance(value, date) \
        else value


def init(con):
    con.executescript(SCHEMA)
    return con


def receive(con, request_id, patient_id, received_on=None):
    """Log a request. The due date is computed NOW, not when someone asks.

    A deadline that has to be derived on demand is a deadline nobody is
    watching. Storing it makes `overdue()` a query rather than a calculation
    somebody has to remember to perform.
    """
    received = _d(received_on or date.today())
    due = received + timedelta(days=RESPONSE_DAYS)
    con.execute(
        "INSERT INTO disclosure_request (request_id, patient_id, received_on, "
        "due_on) VALUES (?,?,?,?)",
        (request_id, patient_id, received.isoformat(), due.isoformat()))
    con.commit()
    return {"request_id": request_id, "due_on": due.isoformat(),
            "days": RESPONSE_DAYS}


def extend(con, request_id, reason, notified_on=None):
    """The single permitted extension. Refuses a second one, and refuses a
    silent one -- 164.528(c)(1) requires written notice with a reason and a
    date, so an extension with no reason recorded is not an extension."""
    row = con.execute(
        "SELECT due_on, extended FROM disclosure_request WHERE request_id = ?",
        (request_id,)).fetchone()
    if row is None:
        raise RequestError("no request %r" % request_id)
    due, extended = row
    if extended:
        raise RequestError(
            "request %r has already been extended once; 164.528(c)(1) permits "
            "one extension of up to 30 days and no more" % request_id)
    if not (reason or "").strip():
        raise RequestError(
            "an extension requires a written reason and a date. Recording one "
            "without a reason would leave nothing to notify the individual of")

    new_due = _d(due) + timedelta(days=EXTENSION_DAYS)
    con.execute(
        "UPDATE disclosure_request SET due_on = ?, extended = 1, "
        "extension_reason = ?, extension_notified_on = ? WHERE request_id = ?",
        (new_due.isoformat(), reason,
         _d(notified_on or date.today()).isoformat(), request_id))
    con.commit()
    return {"request_id": request_id, "due_on": new_due.isoformat()}


def previous_free_accounting(con, patient_id, as_of=None):
    """When this patient last received a no-charge accounting, or None."""
    row = con.execute(
        "SELECT MAX(responded_on) FROM disclosure_request "
        "WHERE patient_id = ? AND responded_on IS NOT NULL "
        "AND fee_charged = 0", (patient_id,)).fetchone()
    return row[0] if row and row[0] else None


def fee_allowed(con, patient_id, as_of=None):
    """May a fee be charged for the next accounting? Returns (bool, reason).

    THE FIRST ONE IN TWELVE MONTHS IS FREE. Getting this backwards is a
    straightforward violation, and it is easy to get backwards because the
    natural implementation -- charge unless told otherwise -- is exactly wrong.
    """
    as_of = _d(as_of or date.today())
    last = previous_free_accounting(con, patient_id)
    if last is None:
        return False, ("no free accounting provided in the last 12 months; "
                       "164.528(c)(2) requires this one at no charge")
    gap = (as_of - _d(last)).days
    if gap < FREE_PERIOD_DAYS:
        return False, ("a free accounting was provided %d days ago; the next "
                       "free one is due after %d days"
                       % (gap, FREE_PERIOD_DAYS))
    return True, ("the last no-charge accounting was %d days ago, so a fee "
                  "may be charged -- provided the individual is notified in "
                  "advance and given a chance to withdraw" % gap)


def research_summary(rows, minimum=RESEARCH_SUMMARY_MIN):
    """Group research disclosures, applying the 50-or-more summary exception.

    THE THRESHOLD IS PER PROTOCOL, NOT PER REQUEST. Two protocols of 30
    records each do not qualify, and adding them to 60 would replace a required
    itemisation with a summary the individual is not obliged to accept.

    Grouping is on `protocol`, which exists as its own column precisely
    because of this. It used to group on `basis` -- but `basis` also holds the
    LEGAL basis and is auto-filled from the purpose when the caller supplies
    none, so sixty research disclosures with no protocol all shared the string
    "research is accountable..." and were summarised together under it.

    That is the exception firing where it does not apply: it replaces an
    itemisation the individual is entitled to with a summary they are not
    obliged to accept. A research disclosure with no protocol recorded CANNOT
    be summarised -- there is nothing to summarise it under -- so it stays
    itemised.
    """
    protocols = {}
    itemised = []
    for row in rows:
        if (row.get("purpose") or "").lower() != "research":
            itemised.append(row)
            continue
        protocol = (row.get("protocol") or "").strip()
        if not protocol:
            itemised.append(row)
            continue
        protocols.setdefault(protocol, []).append(row)

    summaries = []
    for protocol, group in sorted(protocols.items()):
        if len(group) >= minimum:
            # `accounting()` names the column `date`, not `disclosed_at`.
            # A first version read the wrong key and silently produced a
            # summary with no date range at all -- which is worse than an
            # error, because "PROTOCOL-A, 60 disclosures, None..None" looks
            # like a formatting glitch rather than a missing fact the
            # individual is entitled to.
            dates = sorted(r.get("date") for r in group if r.get("date"))
            summaries.append({
                "protocol": protocol,
                "n_disclosures": len(group),
                "first": dates[0] if dates else None,
                "last": dates[-1] if dates else None,
                "recipients": sorted({r.get("recipient") for r in group
                                      if r.get("recipient")}),
                "basis": "164.528(b)(4): 50 or more research disclosures "
                         "under one protocol may be given as a summary",
            })
        else:
            itemised.extend(group)

    return {"itemised": itemised, "research_summaries": summaries}


def respond(con, request_id, disclosure_con, as_of=None, charge_fee=False,
            ba_con=None):
    """Produce the response, and close the clock. Refuses an unlawful fee."""
    row = con.execute(
        "SELECT patient_id, received_on, due_on, extended, responded_on "
        "FROM disclosure_request WHERE request_id = ?",
        (request_id,)).fetchone()
    if row is None:
        raise RequestError("no request %r" % request_id)
    patient_id, received_on, due_on, extended, responded_on = row
    if responded_on:
        raise RequestError("request %r was already answered on %s"
                           % (request_id, responded_on))

    as_of = _d(as_of or date.today())
    allowed, fee_reason = fee_allowed(con, patient_id, as_of)
    if charge_fee and not allowed:
        raise RequestError(
            "refusing to charge for this accounting: %s" % fee_reason)

    account = disclosures.accounting(disclosure_con, patient_id, as_of=as_of)
    grouped = research_summary(account.get("disclosures", []))

    on_time = as_of <= _d(due_on)
    con.execute(
        "UPDATE disclosure_request SET responded_on = ?, fee_charged = ?, "
        "status = ? WHERE request_id = ?",
        (as_of.isoformat(), int(bool(charge_fee)),
         "answered" if on_time else "answered-late", request_id))
    con.commit()

    return {
        "request_id": request_id,
        "patient_id": patient_id,
        "received_on": received_on,
        "due_on": due_on,
        "responded_on": as_of.isoformat(),
        "days_taken": (as_of - _d(received_on)).days,
        "on_time": on_time,
        "extended": bool(extended),
        "fee_charged": bool(charge_fee),
        "fee_reason": fee_reason,
        "itemised": grouped["itemised"],
        "research_summaries": grouped["research_summaries"],
        "excludes": account.get("excludes"),
        # Named `completeness_caveats` rather than folded into `excludes`:
        # an exclusion is a thing deliberately left out, a BA gap is a thing
        # that may be missing without anyone knowing.
        "completeness_caveats": (business_associate_gaps(ba_con, as_of)
                                 if ba_con is not None else []),
    }


def overdue(con, as_of=None):
    """Open requests past their due date. The report nobody wants to need."""
    as_of = _d(as_of or date.today()).isoformat()
    rows = con.execute(
        "SELECT request_id, patient_id, received_on, due_on, extended "
        "FROM disclosure_request WHERE responded_on IS NULL AND due_on < ? "
        "ORDER BY due_on", (as_of,)).fetchall()
    return [{"request_id": r[0], "patient_id": r[1], "received_on": r[2],
             "due_on": r[3], "extended": bool(r[4]),
             "days_overdue": (_d(as_of) - _d(r[3])).days} for r in rows]


# ---------------------------------------------------------------------------
# business associates
# ---------------------------------------------------------------------------

BA_SCHEMA = """
CREATE TABLE IF NOT EXISTS business_associate (
    ba_id        TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    reports_every_days INTEGER NOT NULL DEFAULT 90,
    last_reported_on   TEXT
);
"""


def init_business_associates(con):
    con.executescript(BA_SCHEMA)
    return con


def register_business_associate(con, ba_id, name, reports_every_days=90):
    con.execute(
        "INSERT OR REPLACE INTO business_associate "
        "(ba_id, name, reports_every_days, last_reported_on) "
        "VALUES (?,?,?,(SELECT last_reported_on FROM business_associate "
        "WHERE ba_id = ?))",
        (ba_id, name, reports_every_days, ba_id))
    con.commit()


def business_associate_reported(con, ba_id, on=None):
    con.execute("UPDATE business_associate SET last_reported_on = ? "
                "WHERE ba_id = ?",
                (_d(on or date.today()).isoformat(), ba_id))
    con.commit()


def business_associate_gaps(con, as_of=None):
    """Which BAs are overdue to report their disclosures?

    DISCLOSURES MADE BY A BUSINESS ASSOCIATE ON THE ENTITY'S BEHALF ARE THE
    ENTITY'S TO ACCOUNT FOR. If the accounting only covers what this system
    did, it is incomplete by construction -- and incomplete in a direction
    nobody notices, because the list still looks like a list.

    So a response says whether any BA is overdue. An accounting issued while a
    BA has not reported is not necessarily wrong, but it is not known to be
    right, and the individual is entitled to that distinction.
    """
    as_of = _d(as_of or date.today())
    gaps = []
    for ba_id, name, every, last in con.execute(
            "SELECT ba_id, name, reports_every_days, last_reported_on "
            "FROM business_associate ORDER BY ba_id"):
        if last is None:
            gaps.append({"ba_id": ba_id, "name": name,
                         "last_reported_on": None,
                         "days_overdue": None,
                         "why": "has never reported"})
            continue
        overdue_by = (as_of - _d(last)).days - int(every)
        if overdue_by > 0:
            gaps.append({"ba_id": ba_id, "name": name,
                         "last_reported_on": last,
                         "days_overdue": overdue_by,
                         "why": "reports every %d days; last was %d days ago"
                                % (int(every), (as_of - _d(last)).days)})
    return gaps
