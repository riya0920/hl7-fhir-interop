"""Tests for the SMART token layer and the FHIR REST API.

The scope tests are the ones that matter. `patient/Observation.read` means
"Observations FOR THE PATIENT IN CONTEXT", and a server that reads it as a
resource filter has handed a patient-facing app every chart in the system while
appearing to enforce a narrow scope. That failure returns 200 and looks
correct, so nothing but a test aimed at it will find it.
"""

import json
import os
import sys
import threading
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

from http.server import HTTPServer

import demo_api
import serve as SRV
import smart as SM
from store import Principal


# --------------------------------------------------------------------------
# tokens
# --------------------------------------------------------------------------

def _svc(**kw):
    return SM.TokenService(secret=b"test-secret", **kw)


def test_a_token_round_trips():
    s = _svc()
    body = s.verify(s.issue(user_id="u1", role="provider",
                            scopes=["user/Patient.read"]))
    assert body["sub"] == "u1" and body["role"] == "provider"


def test_a_tampered_signature_is_refused():
    s = _svc()
    tok = s.issue(user_id="u1", role="provider", scopes=["user/Patient.read"])
    with pytest.raises(SM.TokenInvalid):
        s.verify(tok[:-4] + "AAAA")


def test_a_tampered_payload_is_refused():
    """The attack the signature exists for: edit the claims, keep the shape."""
    s = _svc()
    tok = s.issue(user_id="u1", role="patient", scopes=["patient/Patient.read"])
    payload, sig = tok.rsplit(".", 1)
    body = json.loads(SM._unb64(payload))
    body["role"] = "admin"
    forged = SM._b64(json.dumps(body, sort_keys=True).encode()) + "." + sig
    with pytest.raises(SM.TokenInvalid):
        s.verify(forged)


def test_an_expired_token_is_refused():
    s = _svc()
    with pytest.raises(SM.TokenExpired):
        s.verify(s.issue(user_id="u1", role="provider",
                         scopes=["user/Patient.read"], ttl=-1))


def test_a_revoked_token_is_refused():
    s = _svc()
    tok = s.issue(user_id="u1", role="provider", scopes=["user/Patient.read"])
    s.verify(tok)
    s.revoke(tok)
    with pytest.raises(SM.TokenInvalid):
        s.verify(tok)


def test_a_token_signed_with_another_secret_is_refused():
    a, b = _svc(), SM.TokenService(secret=b"different")
    tok = a.issue(user_id="u1", role="provider", scopes=["user/Patient.read"])
    with pytest.raises(SM.TokenInvalid):
        b.verify(tok)


def test_a_malformed_token_is_refused_not_crashed():
    s = _svc()
    for bad in ("", "garbage", "no-dot-here", "a.b"):
        with pytest.raises(SM.TokenError):
            s.verify(bad)


# --------------------------------------------------------------------------
# scope semantics
# --------------------------------------------------------------------------

def test_a_scope_covers_only_its_resource():
    assert SM.scope_permits("user/Patient.read", "Patient", "read")
    assert SM.scope_permits("user/Patient.read", "Observation", "read") is None


def test_a_wildcard_scope_covers_any_resource():
    assert SM.scope_permits("user/*.read", "Observation", "read")


def test_a_read_scope_does_not_grant_write():
    assert SM.scope_permits("user/Patient.read", "Patient", "write") is None


def test_smart_v2_access_letters_satisfy_a_read():
    """`.rs` and `.cruds` are SMART v2 spellings of the same permission."""
    for spelling in ("user/Patient.rs", "user/Patient.cruds"):
        assert SM.scope_permits(spelling, "Patient", "read")


def test_the_patient_prefix_requires_a_launch_context():
    """THE SEMANTIC. `patient/` is not a resource filter; it confines the
    request to the token's launch patient."""
    p = SM.scope_permits("patient/Observation.read", "Observation")
    u = SM.scope_permits("user/Observation.read", "Observation")
    assert SM.context_patient_required(p) is True
    assert SM.context_patient_required(u) is False


def test_the_principal_is_derived_from_the_token():
    """Never supplied alongside it: a caller able to pass both would present a
    narrow token and a wide principal, and the token becomes decoration."""
    s = _svc()
    body = s.verify(s.issue(user_id="pa", role="patient",
                            scopes=["patient/Observation.read"],
                            patient_context="pat-1"))
    pr = SM.principal_from_token(body, Principal)
    assert pr.role == "patient" and pr.patient_id == "pat-1"


# --------------------------------------------------------------------------
# the API
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def api():
    store = demo_api.build_store()
    tokens = SM.TokenService(secret=b"test-secret", ttl=900)
    httpd = HTTPServer(("127.0.0.1", 0), SRV.Handler)
    SRV._STATE["store"] = store
    SRV._STATE["tokens"] = tokens
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    pids = [r[0] for r in store.con.execute(
        "SELECT resource_id FROM resource WHERE resource_type='Patient' "
        "ORDER BY resource_id").fetchall()]
    yield base, store, tokens, pids
    httpd.shutdown()
    httpd.server_close()


def _get(base, path, token=None, headers=()):
    r = urllib.request.Request(base + path)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    for k, v in headers:
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read())


def _provider(tokens, pids):
    return tokens.issue(user_id="dr-x", role="provider",
                        scopes=["user/Patient.read", "user/Observation.read"],
                        panel=pids)


def test_no_token_is_401_with_www_authenticate(api):
    base, _s, _t, pids = api
    code, hdrs, body = _get(base, f"/fhir/Patient/{pids[0]}")
    assert code == 401
    assert "Bearer" in hdrs["WWW-Authenticate"]
    assert body["resourceType"] == "OperationOutcome"


def test_errors_are_operation_outcomes_not_plain_json(api):
    """FHIR specifies an error resource. A client written against the spec
    parses it; `{"error": "..."}` forces every consumer to special-case it."""
    base, _s, tokens, pids = api
    for path in (f"/fhir/Medication/x", "/fhir/Observation?nope=1"):
        _c, _h, body = _get(base, path, _provider(tokens, pids))
        assert body["resourceType"] == "OperationOutcome"
        assert body["issue"][0]["diagnostics"]


def test_insufficient_scope_is_403_not_401(api):
    """Refreshing valid credentials will not help, so 401 would send a
    well-behaved client into a loop it can never satisfy."""
    base, _s, tokens, pids = api
    tok = tokens.issue(user_id="pa", role="patient",
                       scopes=["patient/Observation.read"],
                       patient_context=pids[0])
    code, _h, _b = _get(base, f"/fhir/Patient/{pids[0]}", tok)
    assert code == 403


def test_a_patient_scope_cannot_reach_another_patient(api):
    """The breach case. Returns 200 and looks correct if the prefix is treated
    as a resource filter only."""
    base, _s, tokens, pids = api
    tok = tokens.issue(user_id="pa", role="patient",
                       scopes=["patient/Observation.read"],
                       patient_context=pids[0])
    ok, _h, _b = _get(base, f"/fhir/Observation?patient={pids[0]}", tok)
    bad, _h, body = _get(base, f"/fhir/Observation?patient={pids[1]}", tok)
    assert ok == 200 and bad == 403
    assert "scoped to patient" in body["issue"][0]["diagnostics"]


def test_a_patient_scope_without_context_grants_nothing(api):
    base, _s, tokens, _p = api
    tok = tokens.issue(user_id="pa", role="patient",
                       scopes=["patient/Observation.read"])   # no context
    code, _h, body = _get(base, "/fhir/Observation", tok)
    assert code == 403
    assert "launch patient context" in body["issue"][0]["diagnostics"]


def test_an_expired_token_is_401(api):
    base, _s, tokens, pids = api
    tok = tokens.issue(user_id="dr-x", role="provider",
                       scopes=["user/Patient.read"], panel=pids, ttl=-1)
    code, _h, _b = _get(base, f"/fhir/Patient/{pids[0]}", tok)
    assert code == 401


def test_total_counts_matches_only_and_includes_are_marked(api):
    """`total` is the number of MATCHES. Counting includes inflates it, and a
    client paging on `total` walks off the end of a result set that never was
    that long."""
    base, _s, tokens, pids = api
    tok = _provider(tokens, pids)
    _c, _h, plain = _get(base, "/fhir/Observation?_count=50", tok)
    _c, _h, inc = _get(
        base, "/fhir/Observation?_count=50&_include=Observation:patient", tok)
    assert inc["total"] == plain["total"]
    modes = [e["search"]["mode"] for e in inc["entry"]]
    assert modes.count("match") == plain["total"]
    assert "include" in modes
    assert len(inc["entry"]) > len(plain["entry"])


def test_a_next_link_appears_only_when_there_is_a_next_page(api):
    """A `next` link returning an empty Bundle is a client-side infinite loop
    in every naive implementation."""
    base, _s, tokens, pids = api
    tok = _provider(tokens, pids)
    _c, _h, first = _get(base, "/fhir/Observation?_count=2&_offset=0", tok)
    rel = {l["relation"] for l in first["link"]}
    assert "next" in rel and "previous" not in rel

    total = first["total"]
    _c, _h, last = _get(
        base, f"/fhir/Observation?_count=2&_offset={max(0, total - 1)}", tok)
    rel = {l["relation"] for l in last["link"]}
    assert "next" not in rel


def test_paging_does_not_repeat_or_drop_resources(api):
    base, _s, tokens, pids = api
    tok = _provider(tokens, pids)
    _c, _h, all_ = _get(base, "/fhir/Observation?_count=100", tok)
    seen = []
    for off in range(0, all_["total"], 2):
        _c, _h, page = _get(
            base, f"/fhir/Observation?_count=2&_offset={off}", tok)
        seen += [e["resource"]["id"] for e in page["entry"]
                 if e["search"]["mode"] == "match"]
    assert len(seen) == len(set(seen)) == all_["total"]


def test_an_unknown_search_parameter_is_refused_not_ignored(api):
    """FHIR's default is to ignore unknown parameters, which silently returns
    a wider result set than the caller asked for. For a clinical API a
    silently dropped filter is a privacy incident, not a usability quirk."""
    base, _s, tokens, pids = api
    code, _h, body = _get(base, "/fhir/Observation?bogus=1",
                          _provider(tokens, pids))
    assert code == 400
    assert "bogus" in json.dumps(body)


def test_date_prefixes_are_honoured(api):
    """A server ignoring `ge` treats it as equality and returns nothing, which
    reads as 'no data' rather than 'bad query'."""
    base, _s, tokens, pids = api
    tok = _provider(tokens, pids)
    _c, _h, wide = _get(base, "/fhir/Observation?date=ge1900-01-01", tok)
    _c, _h, none_ = _get(base, "/fhir/Observation?date=le1900-01-01", tok)
    assert wide["total"] > 0
    assert none_["total"] == 0


def test_count_is_capped(api):
    base, _s, tokens, pids = api
    _c, _h, body = _get(base, "/fhir/Observation?_count=99999",
                        _provider(tokens, pids))
    assert len(body["entry"]) <= SRV.MAX_COUNT


def test_non_integer_paging_is_a_400(api):
    base, _s, tokens, pids = api
    code, _h, _b = _get(base, "/fhir/Observation?_count=many",
                        _provider(tokens, pids))
    assert code == 400


def test_writes_are_refused(api):
    base, _s, tokens, pids = api
    r = urllib.request.Request(base + f"/fhir/Patient/{pids[0]}", data=b"{}",
                               method="PUT")
    r.add_header("Authorization", f"Bearer {_provider(tokens, pids)}")
    try:
        urllib.request.urlopen(r, timeout=20)
        raise AssertionError("should have been refused")
    except urllib.error.HTTPError as e:
        assert e.code == 405


def test_the_capability_statement_disclaims_conformance(api):
    """It describes what the server does. It is not a certificate that it
    conforms, and the official validator is a Java application that has not
    been run against this."""
    base, _s, _t, _p = api
    _c, _h, body = _get(base, "/metadata")
    assert body["resourceType"] == "CapabilityStatement"
    assert "NOT validated" in body["_note"]


# --------------------------------------------------------------------------
# audit
# --------------------------------------------------------------------------

def test_an_api_layer_denial_is_audited(api):
    """THE GAP THIS CLOSES. A request refused by a scope check never reaches
    `authorised_read`, so without an explicit hook the audit log is blind to
    exactly the traffic an attacker probing scopes produces. Found by the demo
    reporting five 403s and `denied_attempts()` returning zero."""
    base, store, tokens, pids = api
    before = len(store.denied_attempts())
    tok = tokens.issue(user_id="prober", role="patient",
                       scopes=["patient/Observation.read"],
                       patient_context=pids[0])
    code, _h, _b = _get(base, f"/fhir/Observation?patient={pids[1]}", tok)
    assert code == 403
    after = store.denied_attempts()
    assert len(after) == before + 1
    assert any("prober" in str(row) for row in after)


def test_every_returned_search_resource_is_audited_individually(api):
    """'They ran a search' is not an answer to 'who saw this patient'."""
    base, store, tokens, pids = api
    tok = _provider(tokens, pids)
    before = len(store.who_viewed(pids[0]))
    _c, _h, body = _get(base, f"/fhir/Observation?patient={pids[0]}", tok)
    n = sum(1 for e in body["entry"] if e["search"]["mode"] == "match")
    assert len(store.who_viewed(pids[0])) == before + n


def test_an_include_is_a_read_and_is_audited(api):
    """A client that cannot read a Patient directly must not obtain one as a
    side effect of an Observation search."""
    base, store, tokens, pids = api
    tok = _provider(tokens, pids)
    before = store.audit_count()
    _get(base, "/fhir/Observation?_count=3&_include=Observation:patient", tok)
    assert store.audit_count() > before
