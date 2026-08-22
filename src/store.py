"""Resource store, message ledger, authorisation, and the PHI access audit log.

THE AUDIT LOG IS THE POINT OF THIS FILE
---------------------------------------
HIPAA's technical safeguards require audit controls -- mechanisms that record
and examine activity in systems containing ePHI. Expressed in code that means:

  * EVERY read of clinical data produces exactly one audit record;
  * the record says WHO, WHAT resource, WHEN, FROM WHERE, and UNDER WHICH ROLE;
  * the log is APPEND-ONLY and the application cannot write around it;
  * it is queryable, because "show me everyone who viewed patient X this week"
    is a question a privacy officer asks in earnest, usually because someone
    already suspects an answer.

The append-only property is enforced by SQLite triggers that raise on UPDATE and
DELETE, not by convention. A log the application can edit is not an audit log,
it is a table. `test_audit_log_cannot_be_modified_or_deleted` proves the trigger
fires.

Reads go through `authorised_read()`, which is the ONLY path to clinical data,
and it writes the audit record itself rather than trusting each call site to
remember. `test_audit_completeness_every_read_is_logged` instruments a sequence
of reads and asserts the counts match exactly.

BREAK-THE-GLASS
---------------
Emergency access exists because a system that cannot be overridden in an
emergency gets overridden by other means -- shared logins, borrowed badges,
the record printed and left on a desk. So it is provided, and made expensive:
a mandatory free-text reason, a loud flag on the record, and a separate query
that lists every use for review. The control is not prevention, it is
after-the-fact accountability that someone will actually look at.

ADMIN HAS NO CLINICAL ACCESS
----------------------------
`admin` can manage users and see message-flow operations, and cannot read a
single Observation. Administrative privilege and clinical privilege are
different axes, and conflating them is how "IT can see everyone's chart"
happens. When a real administrator pushes back, the answer is minimum
necessary: if their job needs clinical data, the role is wrong and needs
redesigning, not an exception grant -- because an exception is invisible to
the next reviewer while a role is not.
"""

from __future__ import annotations

import json
import sqlite3
import time

CLINICAL_TYPES = {"Observation", "Condition", "Encounter", "DiagnosticReport",
                  "MedicationStatement"}
DEMOGRAPHIC_TYPES = {"Patient"}


class AccessDenied(Exception):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS resource (
    resource_type TEXT NOT NULL,
    resource_id   TEXT NOT NULL,
    patient_id    TEXT,
    version       INTEGER NOT NULL DEFAULT 1,
    body          TEXT NOT NULL,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (resource_type, resource_id)
);
CREATE INDEX IF NOT EXISTS idx_resource_patient ON resource(patient_id);

CREATE TABLE IF NOT EXISTS message_ledger (
    control_id   TEXT PRIMARY KEY,
    message_type TEXT,
    received_at  REAL,
    status       TEXT,
    detail       TEXT
);

CREATE TABLE IF NOT EXISTS dead_letter (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id TEXT,
    received_at REAL,
    reason     TEXT,
    raw        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_encounter (
    visit_id   TEXT PRIMARY KEY,
    patient_id TEXT,
    body       TEXT,
    received_at REAL
);

CREATE TABLE IF NOT EXISTS audit_log (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    at            REAL NOT NULL,
    principal     TEXT NOT NULL,
    role          TEXT NOT NULL,
    action        TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id   TEXT,
    patient_id    TEXT,
    source_ip     TEXT,
    outcome       TEXT NOT NULL,
    break_glass   INTEGER NOT NULL DEFAULT 0,
    reason        TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_patient ON audit_log(patient_id, at);
CREATE INDEX IF NOT EXISTS idx_audit_principal ON audit_log(principal, at);

-- Append-only, enforced by the database rather than by good intentions.
CREATE TRIGGER IF NOT EXISTS audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE is forbidden');
END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE is forbidden');
END;
"""


class Principal:
    """Who is asking. `scopes` mirror SMART-on-FHIR scope strings."""

    def __init__(self, user_id, role, patient_id=None, panel=None,
                 source_ip="127.0.0.1"):
        self.user_id = user_id
        self.role = role                    # patient | provider | admin
        self.patient_id = patient_id        # for role=patient
        self.panel = set(panel or ())       # for role=provider
        self.source_ip = source_ip

    @property
    def scopes(self):
        return {
            "patient": ["patient/*.read"],
            "provider": ["user/*.read"],
            "admin": ["user/Practitioner.read", "user/AuditEvent.read"],
        }[self.role]

    def __repr__(self):
        return f"<Principal {self.user_id} role={self.role}>"


class Store:
    def __init__(self, path=":memory:"):
        self.con = sqlite3.connect(path, check_same_thread=False)
        self.con.executescript(SCHEMA)
        self.con.commit()

    # -- ingestion -------------------------------------------------------
    def seen_control_id(self, control_id):
        row = self.con.execute(
            "SELECT status FROM message_ledger WHERE control_id = ?",
            (control_id,)).fetchone()
        return row[0] if row else None

    def record_message(self, control_id, message_type, status, detail=""):
        self.con.execute(
            "INSERT OR REPLACE INTO message_ledger VALUES (?,?,?,?,?)",
            (control_id, message_type, time.time(), status, detail))
        self.con.commit()

    def dead_letter(self, control_id, reason, raw):
        """Preserve the ENTIRE original message. A dead letter that has been
        parsed, normalised or truncated cannot be replayed, and replay is the
        only reason to keep it."""
        self.con.execute(
            "INSERT INTO dead_letter (control_id, received_at, reason, raw) "
            "VALUES (?,?,?,?)",
            (control_id, time.time(), reason,
             raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw))
        self.con.commit()

    def dead_letters(self):
        return self.con.execute(
            "SELECT seq, control_id, reason, raw FROM dead_letter "
            "ORDER BY seq").fetchall()

    def upsert(self, resource, patient_id=None):
        """Insert or version-bump. Upsert rather than insert is what makes an
        A08 update arriving before its A01 admit survivable."""
        rt, rid = resource["resourceType"], resource["id"]
        pid = patient_id or _patient_ref(resource)
        row = self.con.execute(
            "SELECT version FROM resource WHERE resource_type=? AND resource_id=?",
            (rt, rid)).fetchone()
        version = (row[0] + 1) if row else 1
        self.con.execute(
            "INSERT OR REPLACE INTO resource VALUES (?,?,?,?,?,?)",
            (rt, rid, pid, version, json.dumps(resource), time.time()))
        self.con.commit()
        return version

    def get_raw(self, resource_type, resource_id):
        row = self.con.execute(
            "SELECT body FROM resource WHERE resource_type=? AND resource_id=?",
            (resource_type, resource_id)).fetchone()
        return json.loads(row[0]) if row else None

    def count(self, resource_type=None):
        if resource_type:
            return self.con.execute(
                "SELECT COUNT(*) FROM resource WHERE resource_type=?",
                (resource_type,)).fetchone()[0]
        return self.con.execute("SELECT COUNT(*) FROM resource").fetchone()[0]

    # -- authorisation ---------------------------------------------------
    def _may_read(self, principal, resource_type, patient_id):
        if principal.role == "admin":
            # Administrative privilege is not clinical privilege.
            return resource_type not in CLINICAL_TYPES | DEMOGRAPHIC_TYPES
        if principal.role == "patient":
            return patient_id is not None and patient_id == principal.patient_id
        if principal.role == "provider":
            return patient_id in principal.panel
        return False

    def authorised_read(self, principal, resource_type, resource_id,
                        break_glass=False, reason=None):
        """The ONLY path to a stored resource. Always writes exactly one audit
        record, whether the read succeeded or was denied -- a denied access
        attempt is often the more interesting one."""
        body = self.get_raw(resource_type, resource_id)
        patient_id = None
        if body:
            patient_id = (body["id"] if resource_type == "Patient"
                          else _patient_ref(body))

        allowed = self._may_read(principal, resource_type, patient_id)
        if not allowed and break_glass:
            if not reason or not reason.strip():
                self._audit(principal, "read", resource_type, resource_id,
                            patient_id, "denied", break_glass=1,
                            reason="break-glass attempted without a reason")
                raise AccessDenied("break-the-glass requires a reason")
            if principal.role == "admin":
                self._audit(principal, "read", resource_type, resource_id,
                            patient_id, "denied", break_glass=1, reason=reason)
                raise AccessDenied(
                    "break-the-glass is a CLINICAL override and does not grant "
                    "administrative users clinical access")
            allowed = True

        outcome = "success" if (allowed and body) else (
            "not-found" if allowed else "denied")
        self._audit(principal, "read", resource_type, resource_id, patient_id,
                    outcome, break_glass=int(bool(break_glass and allowed)),
                    reason=reason)
        if not allowed:
            raise AccessDenied(
                f"{principal.role} {principal.user_id} may not read "
                f"{resource_type}/{resource_id}")
        return body

    def authorised_search(self, principal, resource_type, patient_id=None,
                          code=None, date_from=None, date_to=None,
                          count=20, offset=0):
        """Search with paging. Every returned resource is audited individually,
        because 'they ran a search' is not an answer to 'who saw this patient'."""
        q = "SELECT resource_id, patient_id, body FROM resource WHERE resource_type=?"
        args = [resource_type]
        if patient_id:
            q += " AND patient_id=?"
            args.append(patient_id)
        q += " ORDER BY resource_id"
        rows = self.con.execute(q, args).fetchall()

        matched = []
        for rid, pid, body in rows:
            res = json.loads(body)
            if code:
                codings = (res.get("code") or {}).get("coding") or []
                if not any(c.get("code") == code for c in codings):
                    continue
            if date_from or date_to:
                eff = res.get("effectiveDateTime") or ""
                if date_from and eff[:10] < date_from:
                    continue
                if date_to and eff[:10] > date_to:
                    continue
            if not self._may_read(principal, resource_type,
                                  res["id"] if resource_type == "Patient" else pid):
                continue
            matched.append(res)

        page = matched[offset:offset + count]
        for res in page:
            self._audit(principal, "search-read", resource_type, res["id"],
                        res["id"] if resource_type == "Patient"
                        else _patient_ref(res), "success")
        return page, len(matched)

    def audit_api_denial(self, principal, action, resource_type,
                         resource_id=None, reason=None, patient_id=None):
        """Record an authorisation failure raised ABOVE the store.

        THE GAP THIS CLOSES. `authorised_read` audits every denial it makes,
        but a request refused higher up -- by a scope check at the API boundary
        -- never reaches it. The first run of the API demo made that visible:
        five 403 responses and `denied_attempts()` returning zero, while the
        demo's own narration claimed denied reads were audited.

        An attacker probing scopes produces exactly that traffic and nothing
        else. If the only audited denials are the ones the store itself
        refuses, the log is blind to the reconnaissance and records only the
        successful access at the end of it.
        """
        self._audit(principal, action, resource_type, resource_id or "-",
                    patient_id, "denied", break_glass=0, reason=reason)

    # -- audit -----------------------------------------------------------
    def _audit(self, principal, action, resource_type, resource_id, patient_id,
               outcome, break_glass=0, reason=None):
        self.con.execute(
            "INSERT INTO audit_log (at, principal, role, action, resource_type,"
            " resource_id, patient_id, source_ip, outcome, break_glass, reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), principal.user_id, principal.role, action,
             resource_type, resource_id, patient_id, principal.source_ip,
             outcome, break_glass, reason))
        self.con.commit()

    def audit_count(self):
        return self.con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

    def who_viewed(self, patient_id, since=None):
        """'Show me everyone who viewed patient X this week.' The demo."""
        q = ("SELECT at, principal, role, action, resource_type, resource_id,"
             " outcome, break_glass, reason FROM audit_log WHERE patient_id=?")
        args = [patient_id]
        if since:
            q += " AND at >= ?"
            args.append(since)
        return self.con.execute(q + " ORDER BY at", args).fetchall()

    def break_glass_uses(self):
        return self.con.execute(
            "SELECT at, principal, role, resource_type, resource_id, "
            "patient_id, reason FROM audit_log WHERE break_glass=1 ORDER BY at"
        ).fetchall()

    def denied_attempts(self):
        return self.con.execute(
            "SELECT at, principal, role, resource_type, resource_id, patient_id"
            " FROM audit_log WHERE outcome='denied' ORDER BY at").fetchall()


def _patient_ref(resource):
    for key in ("subject", "patient"):
        ref = (resource.get(key) or {}).get("reference")
        if ref:
            return ref.split("/")[-1]
    if resource.get("resourceType") == "Patient":
        return resource["id"]
    return None
