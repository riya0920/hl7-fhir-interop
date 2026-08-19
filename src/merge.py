"""ADT^A40 patient merge -- the hardest message in the feed.

WHY A40 IS THE ONE THAT BREAKS THINGS
-------------------------------------
Every other ADT message adds or updates a record. A40 says "these two records
were always the same person" and asks a downstream system to rewrite history.
Everything that makes distributed data hard shows up at once:

  * it is DESTRUCTIVE if implemented naively. Re-pointing references and
    deleting the loser loses the audit trail of what the loser used to say,
    and merges are sometimes wrong.
  * it CHAINS. A merges into B on Monday; B merges into C on Tuesday. A query
    for A on Wednesday must find C, and a system that follows one hop returns
    a patient that no longer exists.
  * it can CYCLE, through operator error or a replayed feed out of order. A
    naive follower loops forever.
  * it must be IDEMPOTENT. Feeds get replayed, and a merge applied twice must
    not move data twice or corrupt the link graph.
  * it must be REVERSIBLE, because merging two patients who are not the same
    person is a patient-safety event -- one person's allergies attached to
    another's chart -- and the recovery path cannot be "restore last night's
    backup".

THE DESIGN, AND WHAT IT REFUSES TO DO
-------------------------------------
**Nothing is deleted.** The surviving record gains the loser's clinical
resources; the loser is marked `active: false` and gains a FHIR
`Patient.link` of type `replaced-by`. The survivor gains a reciprocal
`replaces` link. The loser's own identifiers are preserved, so a query on the
old MRN still resolves -- which is essential, because outside systems will keep
sending the old identifier for years.

**Resolution follows the chain to the end**, with cycle detection that raises
rather than looping. `resolve()` is the only sanctioned way to turn an
identifier into a current patient.

**Unmerge is implemented**, because a merge that cannot be undone is a
one-way door on a decision that is sometimes wrong. It restores the link
graph and moves back exactly the resources the merge moved -- which is only
possible because the merge RECORDED what it moved rather than mutating in
place and forgetting.
"""

from __future__ import annotations

import json
import time


class MergeError(Exception):
    pass


class MergeCycle(MergeError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS patient_merge (
    merge_id     TEXT PRIMARY KEY,
    control_id   TEXT,
    survivor_id  TEXT NOT NULL,
    merged_id    TEXT NOT NULL,
    at           REAL NOT NULL,
    moved_json   TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'applied'
);
CREATE INDEX IF NOT EXISTS idx_merge_merged ON patient_merge(merged_id);
"""


def ensure_schema(store):
    store.con.executescript(SCHEMA)
    store.con.commit()


# ---------------------------------------------------------------------------
def parse_a40(msg):
    """Extract (survivor_mrn, merged_mrn) from an A40.

    PID-3 carries the SURVIVING identifier; MRG-1 carries the one being
    retired. Getting these the wrong way round merges the wrong direction and
    is not detectable from the data afterwards, which is why the mapping is
    written down here and tested rather than inferred at the call site.
    """
    pid = msg.first("PID")
    mrg = msg.first("MRG")
    if pid is None or mrg is None:
        raise MergeError("A40 requires both PID and MRG segments")
    survivor = pid.component(3, 1)
    merged = mrg.component(1, 1)
    if not survivor or not merged:
        raise MergeError("A40 missing an identifier in PID-3 or MRG-1")
    if survivor == merged:
        raise MergeError("A40 merges a patient into itself")
    return survivor, merged


def resolve(store, patient_id, max_hops=20):
    """Follow the merge chain to the currently surviving patient.

    Cycles raise rather than loop. A cycle is always a data error -- operator
    mistake or an out-of-order replay -- and silently breaking out of the loop
    would return an arbitrary member of the cycle, which is worse than failing.
    """
    seen = [patient_id]
    current = patient_id
    for _ in range(max_hops):
        row = store.con.execute(
            "SELECT survivor_id FROM patient_merge "
            "WHERE merged_id=? AND status='applied'", (current,)).fetchone()
        if row is None:
            return current
        current = row[0]
        if current in seen:
            raise MergeCycle(f"merge cycle: {' -> '.join(seen + [current])}")
        seen.append(current)
    raise MergeCycle(f"merge chain longer than {max_hops} hops: {seen}")


def apply_merge(store, survivor_mrn, merged_mrn, control_id=None):
    """Merge `merged` into `survivor`. Idempotent by (survivor, merged).

    Returns a dict describing what moved. Nothing is deleted.
    """
    ensure_schema(store)
    survivor_id = f"pat-{survivor_mrn}"
    merged_id = f"pat-{merged_mrn}"

    existing = store.con.execute(
        "SELECT merge_id FROM patient_merge WHERE survivor_id=? AND merged_id=? "
        "AND status='applied'", (survivor_id, merged_id)).fetchone()
    if existing:
        return {"merge_id": existing[0], "already_applied": True,
                "moved": 0, "survivor": survivor_id, "merged": merged_id}

    survivor = store.get_raw("Patient", survivor_id)
    loser = store.get_raw("Patient", merged_id)
    if survivor is None:
        raise MergeError(f"survivor {survivor_id} not found")
    if loser is None:
        raise MergeError(f"merged patient {merged_id} not found")

    # Resolve first: merging into a patient that has itself been merged must
    # follow through to the real survivor, or the chain grows a dead end.
    survivor_id = resolve(store, survivor_id)

    rows = store.con.execute(
        "SELECT resource_type, resource_id, body FROM resource "
        "WHERE patient_id=? AND resource_type != 'Patient'", (merged_id,)
    ).fetchall()

    moved = []
    for rt, rid, body in rows:
        res = json.loads(body)
        for key in ("subject", "patient"):
            if key in res and isinstance(res[key], dict):
                res[key] = {"reference": f"Patient/{survivor_id}"}
        store.con.execute(
            "UPDATE resource SET patient_id=?, body=? "
            "WHERE resource_type=? AND resource_id=?",
            (survivor_id, json.dumps(res), rt, rid))
        moved.append({"resource_type": rt, "resource_id": rid,
                      "from_patient": merged_id})

    # FHIR Patient.link, both directions. The loser stays queryable.
    loser["active"] = False
    loser.setdefault("link", []).append({
        "other": {"reference": f"Patient/{survivor_id}"}, "type": "replaced-by"})
    store.upsert(loser, patient_id=merged_id)

    survivor_res = store.get_raw("Patient", survivor_id)
    survivor_res.setdefault("link", []).append({
        "other": {"reference": f"Patient/{merged_id}"}, "type": "replaces"})
    # the retired identifier is preserved on the survivor, because outside
    # systems will keep sending it for years
    for ident in loser.get("identifier", []):
        if ident not in survivor_res.get("identifier", []):
            survivor_res.setdefault("identifier", []).append(
                {**ident, "use": "old"})
    store.upsert(survivor_res, patient_id=survivor_id)

    merge_id = f"merge-{merged_mrn}-{survivor_mrn}-{int(time.time()*1000)}"
    store.con.execute(
        "INSERT INTO patient_merge VALUES (?,?,?,?,?,?,?)",
        (merge_id, control_id, survivor_id, merged_id, time.time(),
         json.dumps(moved), "applied"))
    store.con.commit()
    return {"merge_id": merge_id, "already_applied": False,
            "moved": len(moved), "survivor": survivor_id, "merged": merged_id}


def unmerge(store, merge_id):
    """Reverse a merge. Only possible because the merge recorded what it moved.

    A merge that cannot be undone is a one-way door on a decision that is
    sometimes wrong, and merging two patients who are not the same person is a
    patient-safety event -- one person's allergies on another's chart. The
    recovery path cannot be "restore last night's backup", because that also
    discards every legitimate change made since.
    """
    row = store.con.execute(
        "SELECT survivor_id, merged_id, moved_json, status FROM patient_merge "
        "WHERE merge_id=?", (merge_id,)).fetchone()
    if row is None:
        raise MergeError(f"unknown merge {merge_id}")
    survivor_id, merged_id, moved_json, status = row
    if status != "applied":
        return {"merge_id": merge_id, "already_reversed": True, "restored": 0}

    moved = json.loads(moved_json)
    for m in moved:
        res = store.get_raw(m["resource_type"], m["resource_id"])
        if res is None:
            continue
        for key in ("subject", "patient"):
            if key in res and isinstance(res[key], dict):
                res[key] = {"reference": f"Patient/{merged_id}"}
        store.con.execute(
            "UPDATE resource SET patient_id=?, body=? "
            "WHERE resource_type=? AND resource_id=?",
            (merged_id, json.dumps(res), m["resource_type"], m["resource_id"]))

    loser = store.get_raw("Patient", merged_id)
    if loser:
        loser["active"] = True
        loser["link"] = [l for l in loser.get("link", [])
                         if l.get("type") != "replaced-by"]
        store.upsert(loser, patient_id=merged_id)
    survivor = store.get_raw("Patient", survivor_id)
    if survivor:
        survivor["link"] = [
            l for l in survivor.get("link", [])
            if not (l.get("type") == "replaces"
                    and l.get("other", {}).get("reference", "").endswith(merged_id))]
        survivor["identifier"] = [i for i in survivor.get("identifier", [])
                                  if i.get("use") != "old"]
        store.upsert(survivor, patient_id=survivor_id)

    store.con.execute("UPDATE patient_merge SET status='reversed' "
                      "WHERE merge_id=?", (merge_id,))
    store.con.commit()
    return {"merge_id": merge_id, "already_reversed": False,
            "restored": len(moved)}


def merge_history(store, patient_id=None):
    q = ("SELECT merge_id, survivor_id, merged_id, at, status FROM patient_merge")
    args = ()
    if patient_id:
        q += " WHERE survivor_id=? OR merged_id=?"
        args = (patient_id, patient_id)
    return store.con.execute(q + " ORDER BY at", args).fetchall()
