"""End-to-end demo: MLLP feed -> parse -> map -> store -> FHIR search -> audit.

Run:  python run_demo.py
"""

from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

import feed
import mllp
from ingest import Ingestor
from store import AccessDenied, Principal, Store

OUT = "out"


def main():
    os.makedirs(OUT, exist_ok=True)
    store = Store()
    ing = Ingestor(store)

    # ---- MLLP over a real socket ----------------------------------------
    server = mllp.MllpServer(ing.handle).start()
    print("=" * 76)
    print(f"MLLP LISTENER on 127.0.0.1:{server.port}")
    print("=" * 76)
    print("  Real TCP, real 0x0B / 0x1C 0x0D framing, synchronous ACKs.")

    acks = {}
    t0 = time.time()
    with mllp.MllpClient(port=server.port) as client:
        for name, raw in feed.feed():
            ack = client.send(raw)
            code = ack.split("MSA|")[1][:2] if "MSA|" in ack else "??"
            acks[name] = code
            expected = feed.EXPECTATIONS[name]["ack"]
            mark = "ok" if code == expected else "MISMATCH"
            print(f"  {name:<28} -> {code}  (expected {expected})  {mark}")
    elapsed = time.time() - t0
    server.stop()

    n = len(feed.FEED_ORDER)
    print(f"\n  {n} messages round-tripped in {elapsed*1000:.0f} ms "
          f"({n/elapsed:,.0f} msg/s including ACK wait)")
    print("  Hardware: single core, loopback TCP, in-memory SQLite. This is a")
    print("  correctness demo, not a throughput benchmark -- there is no")
    print("  concurrency, no disk, and no network.")

    # ---- what got built --------------------------------------------------
    print("\n" + "=" * 76)
    print("INGESTION RESULT")
    print("=" * 76)
    for k, v in ing.stats.items():
        print(f"  {k:<22}{v:>6}")
    print(f"  {'Patient resources':<22}{store.count('Patient'):>6}")
    print(f"  {'Encounter resources':<22}{store.count('Encounter'):>6}")
    print(f"  {'Observation resources':<22}{store.count('Observation'):>6}")

    print("\n  dead letters (full original preserved for replay):")
    for seq, cid, reason, raw in store.dead_letters():
        print(f"    [{seq}] {reason}  raw={raw[:44]!r}")

    if ing.warnings:
        print("\n  mapping warnings (accepted, not discarded):")
        for w in dict.fromkeys(ing.warnings):
            print(f"    - {w}")

    if ing.flag_disagreements:
        print("\n  OBX-8 flag vs reference range disagreements:")
        for d in ing.flag_disagreements:
            print(f"    {d['code']}: value {d['value']} in range {d['range']} "
                  f"but sender flagged {d['flag']}")
        print("    Action: the sender's flag is emitted unchanged. Their lab")
        print("    knows their analyser, their reference population and their")
        print("    delta checks; we do not own the clinical truth. The")
        print("    disagreement is surfaced for a human rather than resolved.")

    # ---- golden corpus verification -------------------------------------
    print("\n" + "=" * 76)
    print("GOLDEN CORPUS")
    print("=" * 76)
    checks, passed = [], 0
    pat = store.get_raw("Patient", "pat-3000003")
    checks.append(("escaped \\T\\ -> & in family name",
                   pat and pat["name"][0]["family"] == "SMITH & JONES"))
    checks.append(("escaped \\S\\ -> ^ in address line",
                   pat and pat["address"][0]["line"][0] == "1 A^B PLAZA"))
    sparse = store.get_raw("Patient", "pat-5000005")
    checks.append(("missing assigning authority -> default namespace",
                   sparse and sparse["identifier"][0]["system"].startswith("urn:oid:2.16")))
    checks.append(("sparse PID -> gender unknown, not a crash",
                   sparse and sparse["gender"] == "unknown"))
    legacy = store.get_raw("Patient", "pat-6000006")
    checks.append(("legacy sex code A -> other + original preserved",
                   legacy and legacy["gender"] == "other"
                   and legacy["_gender"]["extension"][0]["valueCode"] == "A"))
    zpat = store.get_raw("Patient", "pat-4000004")
    checks.append(("Z-segments preserved, not dropped",
                   zpat and len(zpat.get("extension", [])) == 2))
    a08 = store.get_raw("Patient", "pat-2000002")
    checks.append(("A08 before A01 -> patient upserted anyway", a08 is not None))
    enc = store.get_raw("Encounter", "enc-V0001")
    checks.append(("A03 discharge -> encounter status finished",
                   enc and enc["status"] == "finished"))
    obs_ids = [r[0] for r in store.con.execute(
        "SELECT resource_id FROM resource WHERE resource_type='Observation'")]
    checks.append(("repeated OBX -> 5 observations", len(obs_ids) == 5))
    glucose = store.get_raw("Observation", "obs-MSG00008-0")
    checks.append(("OBX-8 H -> interpretation H",
                   glucose and glucose["interpretation"][0]["coding"][0]["code"] == "H"))
    checks.append(("OBX-7 range parsed to low/high",
                   glucose and glucose["referenceRange"][0]["low"]["value"] == 70.0))
    checks.append(("duplicate control id ignored", ing.stats["duplicates"] == 1))

    for label, ok in checks:
        passed += bool(ok)
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    print(f"\n  {passed}/{len(checks)} golden checks pass")

    # ---- patient merge ----------------------------------------------------
    print()
    print("=" * 76)
    print("A40 PATIENT MERGE -- the hardest ADT message")
    print("=" * 76)
    import merge as MG
    print(f"  merges applied: {ing.stats['merges']}, "
          f"clinical resources re-pointed: {ing.stats['resources_repointed']}")
    for m in ing.merges:
        print(f"    {m['merged']} -> {m['survivor']}  "
              f"({m['moved']} resource(s) moved)")
    print()
    print("  Chained resolution (A merged into B, then B into C):")
    for pid in ("pat-4000004", "pat-3000003", "pat-1000001"):
        print(f"    resolve({pid}) -> {MG.resolve(store, pid)}")
    print("    A query for the oldest identifier finds the current patient.")
    print("    A system that follows one hop returns a patient that no")
    print("    longer exists.")
    print()
    loser = store.get_raw("Patient", "pat-3000003")
    survivor = store.get_raw("Patient", "pat-1000001")
    print(f"  the merged record is NOT deleted: active={loser.get('active')}, "
          f"link={loser['link'][0]['type']}")
    print(f"  retired identifiers kept on the survivor: "
          f"{[i['value'] for i in survivor['identifier'] if i.get('use') == 'old']}")
    print("    Outside systems keep sending the old MRN for years. Dropping it")
    print("    means every one of those messages fails to match.")
    print()
    again = MG.apply_merge(store, "1000001", "3000003")
    print(f"  replaying the same merge: already_applied={again['already_applied']}, "
          f"moved={again['moved']}")
    print("    Feeds get replayed. A merge applied twice must not move data")
    print("    twice or corrupt the link graph.")
    print()
    print("  UNMERGE exists, and that is a design position rather than a")
    print("  feature: merging two patients who are not the same person puts")
    print("  one person's allergies on another person's chart. That is a")
    print("  patient-safety event, and the recovery path cannot be 'restore")
    print("  last night's backup' -- which would also discard every")
    print("  legitimate change since. It is reversible only because the merge")
    print("  RECORDED what it moved instead of mutating in place and")
    print("  forgetting.")

    # ---- FHIR search ------------------------------------------------------
    print("\n" + "=" * 76)
    print("FHIR SEARCH (Bundle responses with paging)")
    print("=" * 76)
    provider = Principal("dr.jones", "provider", panel={"pat-1000001"},
                         source_ip="10.0.0.5")
    page, total = store.authorised_search(
        provider, "Observation", patient_id="pat-1000001", count=3, offset=0)
    print(f"  GET /Observation?patient=pat-1000001&_count=3")
    print(f"    total {total}, returned {len(page)}")
    for r in page:
        v = r.get("valueQuantity", {}).get("value", r.get("valueString", ""))
        interp = (r.get("interpretation") or [{}])[0].get("coding", [{}])[0].get("code", "")
        print(f"      {r['code']['text']:<28} {v} {interp}")
    page2, _ = store.authorised_search(
        provider, "Observation", patient_id="pat-1000001", count=3, offset=3)
    print(f"    page 2 returned {len(page2)}")

    page3, _ = store.authorised_search(
        provider, "Observation", patient_id="pat-1000001", code="2345-7")
    print(f"  GET /Observation?patient=pat-1000001&code=2345-7 -> {len(page3)}")

    # ---- authorisation ----------------------------------------------------
    print("\n" + "=" * 76)
    print("AUTHORISATION MATRIX (negative cases are the ones that matter)")
    print("=" * 76)
    patient_a = Principal("jane", "patient", patient_id="pat-1000001")
    patient_b = Principal("ken", "patient", patient_id="pat-7000007")
    admin = Principal("it.admin", "admin")

    cases = [
        ("patient reads OWN record", patient_a, "Patient", "pat-1000001", True),
        ("patient reads ANOTHER patient", patient_a, "Patient", "pat-7000007", False),
        ("patient reads another's Observation", patient_b, "Observation",
         "obs-MSG00008-0", False),
        ("provider reads a panel patient", provider, "Observation",
         "obs-MSG00008-0", True),
        ("provider reads OFF-panel patient", provider, "Patient",
         "pat-7000007", False),
        ("admin reads clinical data", admin, "Observation", "obs-MSG00008-0", False),
        ("admin reads demographics", admin, "Patient", "pat-1000001", False),
    ]
    for label, who, rt, rid, should_allow in cases:
        try:
            store.authorised_read(who, rt, rid)
            got = True
        except AccessDenied:
            got = False
        mark = "ok" if got == should_allow else "POLICY FAILURE"
        print(f"  [{'allow' if got else 'deny ':<5}] {label:<40} {mark}")

    print("\n  admin has NO clinical or demographic access. Administrative")
    print("  privilege and clinical privilege are different axes. When a real")
    print("  administrator pushes back, the answer is minimum necessary: if")
    print("  the job needs clinical data the ROLE is wrong and needs")
    print("  redesigning -- an exception grant is invisible to the next")
    print("  reviewer, a role is not.")

    # ---- break the glass --------------------------------------------------
    print("\n" + "=" * 76)
    print("BREAK-THE-GLASS")
    print("=" * 76)
    er = Principal("dr.emergency", "provider", panel=set(), source_ip="10.0.9.9")
    try:
        er.role = "provider"
        store.authorised_read(er, "Patient", "pat-1000001", break_glass=True)
        print("  emergency access WITHOUT a reason: allowed  <- should not happen")
    except AccessDenied as exc:
        print(f"  without a reason -> denied: {exc}")
    store.authorised_read(er, "Patient", "pat-1000001", break_glass=True,
                          reason="unresponsive patient in ED, identity unconfirmed")
    print("  with a reason      -> allowed, flagged, and logged")
    try:
        store.authorised_read(admin, "Observation", "obs-MSG00008-0",
                              break_glass=True, reason="ticket 4471")
    except AccessDenied as exc:
        print(f"  admin break-glass  -> denied: {exc}")

    # ---- the audit demo ---------------------------------------------------
    print("\n" + "=" * 76)
    print("WHO VIEWED PATIENT pat-1000001?")
    print("=" * 76)
    rows = store.who_viewed("pat-1000001")
    print(f"  {'when':<10}{'principal':<16}{'role':<10}{'action':<14}"
          f"{'resource':<22}{'outcome':<10}{'glass'}")
    for at, principal, role, action, rt, rid, outcome, glass, reason in rows:
        print(f"  {time.strftime('%H:%M:%S', time.localtime(at)):<10}"
              f"{principal:<16}{role:<10}{action:<14}{f'{rt}/{rid}'[:21]:<22}"
              f"{outcome:<10}{'YES' if glass else ''}")

    print(f"\n  total audit records: {store.audit_count()}")
    print(f"  denied attempts:     {len(store.denied_attempts())}")
    print(f"  break-glass uses:    {len(store.break_glass_uses())}")
    for at, principal, role, rt, rid, pid, reason in store.break_glass_uses():
        print(f"    {principal} ({role}) -> {rt}/{rid}: {reason}")

    print("\n  The log is append-only, enforced by SQLite triggers rather than")
    print("  by convention -- see tests/test_interop.py, which proves UPDATE")
    print("  and DELETE both raise. A log the application can write around is")
    print("  not an audit log, it is a table.")

    payload = {"acks": acks, "stats": ing.stats,
               "golden_checks": {label: bool(ok) for label, ok in checks},
               "golden_pass": f"{passed}/{len(checks)}",
               "merges": ing.stats["merges"],
               "resources_repointed": ing.stats["resources_repointed"],
               "audit_records": store.audit_count(),
               "denied": len(store.denied_attempts()),
               "break_glass": len(store.break_glass_uses()),
               "messages_per_sec": n / elapsed}
    with open(f"{OUT}/results.json", "w") as fh:
        json.dump(payload, fh, indent=2, default=str)
    print(f"\nwrote {OUT}/results.json")


if __name__ == "__main__":
    main()
