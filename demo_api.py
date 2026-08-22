"""Exercise the FHIR API, including every refusal.

The refusals are the interesting half. An API demo that only shows the happy
path demonstrates that the code runs, not that the authorisation works -- and
in a clinical API the authorisation IS the product.

Run:  python serve.py --demo
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

import feed
import smart as SM
from ingest import Ingestor
from store import Store

import serve as SRV


def build_store():
    store = Store()
    ing = Ingestor(store)
    for name, raw in feed.feed():
        ing.handle(raw)
    return store


def _req(base, path, token=None, method="GET", body=None, headers=()):
    url = base + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    for k, v in headers:
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read())


def _diag(body):
    try:
        return body["issue"][0]["diagnostics"]
    except Exception:                                  # noqa: BLE001
        return json.dumps(body)[:100]


def main(port=8087):
    store = build_store()
    tokens = SM.TokenService(secret=b"demo-secret", ttl=900)
    httpd = SRV.serve(port, store, tokens)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    pids = [r[0] for r in store.con.execute(
        "SELECT resource_id FROM resource WHERE resource_type='Patient' "
        "ORDER BY resource_id").fetchall()]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else pids[0]

    print("\n" + "=" * 76)
    print("EXERCISING THE FHIR API")
    print("=" * 76)

    # ---- no token ----------------------------------------------------------
    code, hdrs, body = _req(base, f"/fhir/Patient/{p1}")
    print(f"\n  GET /fhir/Patient/{p1} with NO token -> {code}")
    print(f"    WWW-Authenticate: {hdrs.get('WWW-Authenticate')}")
    print(f"    OperationOutcome: {_diag(body)[:80]}")

    # ---- a provider token --------------------------------------------------
    code, _h, tok = _req(base, "/auth/token", method="POST", body={
        "user_id": "dr-adeyemi", "role": "provider",
        "scope": "user/Patient.read user/Observation.read",
        "panel": pids[:2]})
    provider = tok["access_token"]
    print(f"\n  POST /auth/token (provider) -> {code}, "
          f"expires_in {tok['expires_in']}s")

    code, _h, body = _req(base, f"/fhir/Patient/{p1}", provider)
    print(f"  GET /fhir/Patient/{p1} -> {code} "
          f"{body.get('resourceType')}/{body.get('id')}")

    # ---- a patient token, and the scope semantic ---------------------------
    code, _h, tok = _req(base, "/auth/token", method="POST", body={
        "user_id": "patient-a", "role": "patient",
        "scope": "patient/Observation.read", "patient": p1})
    patient_tok = tok["access_token"]
    print(f"\n  POST /auth/token (patient, context={p1}) -> {code}")

    code, _h, body = _req(base, f"/fhir/Observation?patient={p1}", patient_tok)
    print(f"  GET /fhir/Observation?patient={p1} -> {code}, "
          f"total {body.get('total')}")

    code, _h, body = _req(base, f"/fhir/Observation?patient={p2}", patient_tok)
    print(f"  GET /fhir/Observation?patient={p2} (ANOTHER patient) -> {code}")
    print(f"    {_diag(body)[:90]}")
    print("    THE SCOPE SEMANTIC. `patient/Observation.read` is not 'read")
    print("    Observations' -- it is 'read Observations for the patient in")
    print("    context'. Treating the prefix as a resource filter only would")
    print("    hand a patient-facing app every chart in the system.")

    # ---- a scope that does not cover the resource --------------------------
    code, _h, body = _req(base, f"/fhir/Patient/{p1}", patient_tok)
    print(f"\n  GET /fhir/Patient/{p1} with only patient/Observation.read "
          f"-> {code}")
    print(f"    {_diag(body)[:90]}")
    print("    403, not 401: the credentials are valid, so refreshing them")
    print("    will not help. Returning 401 sends a well-behaved client into")
    print("    a token-refresh loop it can never satisfy.")

    # ---- expiry -------------------------------------------------------------
    code, _h, tok = _req(base, "/auth/token", method="POST", body={
        "user_id": "dr-adeyemi", "role": "provider",
        "scope": "user/Patient.read", "panel": pids[:2], "ttl": -1})
    code, hdrs, body = _req(base, f"/fhir/Patient/{p1}", tok["access_token"])
    print(f"\n  GET with an EXPIRED token -> {code}")
    print(f"    {_diag(body)[:90]}")

    # ---- a forged token -----------------------------------------------------
    forged = provider[:-4] + "AAAA"
    code, _h, body = _req(base, f"/fhir/Patient/{p1}", forged)
    print(f"  GET with a TAMPERED signature -> {code}: {_diag(body)[:60]}")

    # ---- revocation ---------------------------------------------------------
    tokens.revoke(provider)
    code, _h, body = _req(base, f"/fhir/Patient/{p1}", provider)
    print(f"  GET with a REVOKED token -> {code}: {_diag(body)[:60]}")

    # reissue for the rest of the demo
    _c, _h, tok = _req(base, "/auth/token", method="POST", body={
        "user_id": "dr-adeyemi", "role": "provider",
        "scope": "user/Patient.read user/Observation.read", "panel": pids})
    provider = tok["access_token"]

    # ---- search semantics ---------------------------------------------------
    print("\n" + "-" * 76)
    print("SEARCH SEMANTICS")
    print("-" * 76)

    code, _h, body = _req(base, "/fhir/Observation?_count=2", provider)
    links = {l["relation"]: l["url"] for l in body.get("link", [])}
    print(f"  GET /fhir/Observation?_count=2 -> total {body['total']}, "
          f"{len(body['entry'])} entries")
    print(f"    links: {sorted(links)}")

    last_offset = max(0, body["total"] - 1)
    code, _h, body = _req(
        base, f"/fhir/Observation?_count=2&_offset={last_offset}", provider)
    links = {l["relation"] for l in body.get("link", [])}
    print(f"  ...at the last page -> links: {sorted(links)}")
    print("    A `next` link is present ONLY if there is a next page. One that")
    print("    returns an empty Bundle is a client-side infinite loop in every")
    print("    naive implementation, and naive is the common case.")

    code, _h, body = _req(
        base, "/fhir/Observation?_include=Observation:patient&_count=3",
        provider)
    modes = {}
    for e in body.get("entry", []):
        modes[e["search"]["mode"]] = modes.get(e["search"]["mode"], 0) + 1
    print(f"\n  GET ...&_include=Observation:patient -> total {body['total']}, "
          f"entries by mode {modes}")
    print("    `total` counts MATCHES only. Counting includes inflates it, and")
    print("    a client paging on `total` walks off the end of a result set")
    print("    that was never that long. Each entry carries its mode so the")
    print("    caller can tell what it asked for from what came with it.")

    code, _h, body = _req(base, "/fhir/Observation?date=ge2024-01-01", provider)
    print(f"\n  GET /fhir/Observation?date=ge2024-01-01 -> {code}, "
          f"total {body.get('total')}")
    print("    The `ge` prefix is a lower bound. A server that ignores it")
    print("    treats the value as equality and returns nothing, which reads")
    print("    as 'no data' rather than 'bad query'.")

    code, _h, body = _req(base, "/fhir/Observation?nonsense=1", provider)
    print(f"\n  GET /fhir/Observation?nonsense=1 -> {code}")
    print(f"    {_diag(body)[:95]}")

    code, _h, body = _req(base, "/fhir/Medication/xyz", provider)
    print(f"  GET /fhir/Medication/xyz (unserved type) -> {code}")

    code, _h, body = _req(base, f"/fhir/Patient/{p1}", provider,
                          method="POST", body={})
    print(f"  POST /fhir/Patient/{p1} -> {code}: {_diag(body)[:60]}")

    # ---- audit --------------------------------------------------------------
    print("\n" + "-" * 76)
    print("EVERY ONE OF THOSE WAS AUDITED")
    print("-" * 76)
    rows = store.who_viewed(p1)
    print(f"  who_viewed({p1}): {len(rows)} record(s)")
    for r in rows[:4]:
        print(f"    {r}")
    print(f"  denied attempts recorded: {len(store.denied_attempts())}")
    print("  A denied read is audited too, and is often the more interesting")
    print("  record. Search audits EACH returned resource individually --")
    print("  'they ran a search' is not an answer to 'who saw this patient'.")

    httpd.shutdown()
    return True


if __name__ == "__main__":
    main()
