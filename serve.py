"""A FHIR R4 REST API over the ingested store.

The README named two gaps: "no HTTP API ... so there are no real FHIR
search-parameter semantics" and "no token issuance, validation, or expiry".
This is both.

FOUR THINGS THAT ARE EASY TO GET SUBTLY WRONG, AND ARE THE POINT
-----------------------------------------------------------------
1. ERRORS ARE `OperationOutcome`, NOT JSON. FHIR specifies an error resource,
   and a client written against the spec parses it. A server returning
   `{"error": "..."}` forces every consumer to special-case it, which is how
   error handling ends up untested on the path that matters.

2. `_include`d RESOURCES MUST NOT COUNT TOWARD `total`, and must be marked
   `entry.search.mode = "include"`. `total` is the number of MATCHES. Counting
   includes inflates it, and a client paging on `total` walks off the end of a
   result set that was never that long. Each entry carries its mode so the
   client can tell what it asked for from what came along with it.

3. A `next` LINK IS PRESENT ONLY IF THERE IS A NEXT PAGE. A `next` link that
   returns an empty Bundle is a client-side infinite loop in every naive
   implementation, and naive implementations are the common case.

4. 401 IS NOT 403. Missing or expired credentials are 401 with a
   `WWW-Authenticate` header telling the client what to do. A valid token
   without sufficient scope is 403 -- refreshing will not help, and returning
   401 sends a well-behaved client into a refresh loop it can never satisfy.

AUTHORISATION IS DERIVED FROM THE TOKEN, NEVER PASSED ALONGSIDE IT.
`Principal` is built from the verified token body, so a caller cannot present a
narrow token and a wide principal. And `patient/*.read` confines the request to
the token's launch patient -- a scope prefix, not just a resource filter.

EVERY READ GOES THROUGH `store.authorised_read` / `authorised_search`, which
audit individually. "They ran a search" is not an answer to "who saw this
patient".

WHAT THIS IS NOT
----------------
No `_history`, no `vread`, no conditional read, no `If-Match`/ETag concurrency,
no write operations at all (POST/PUT/DELETE are refused), no chained or
reverse-chained search, no `_has`, no compartment search, no GraphQL, no
`$everything`, no CapabilityStatement negotiation beyond a static one, no
pagination cursor (offset paging is unstable under concurrent writes), no TLS.

Run:
  python serve.py            serve on :8086
  python serve.py --demo     exercise it, including every refusal
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import smart as SM
from store import AccessDenied, Principal, Store

_STATE = {"store": None, "tokens": None}

SEARCHABLE = {
    "Patient": {"_id", "identifier", "name", "birthdate", "gender"},
    "Observation": {"patient", "subject", "code", "date", "_id"},
    "Encounter": {"patient", "subject", "date", "_id"},
    "Condition": {"patient", "subject", "code", "_id"},
}
MAX_COUNT = 200


def outcome(severity, code, diagnostics, expression=None):
    """A FHIR OperationOutcome -- the spec's error resource."""
    issue = {"severity": severity, "code": code, "diagnostics": diagnostics}
    if expression:
        issue["expression"] = list(expression)
    return {"resourceType": "OperationOutcome", "issue": [issue]}


def bundle(matches, total, *, base, path, query, includes=()):
    """A searchset Bundle with correct `total`, modes, and links."""
    entries = [{"fullUrl": f"{base}/{r['resourceType']}/{r['id']}",
                "resource": r, "search": {"mode": "match"}} for r in matches]
    # INCLUDES ARE MARKED AND ARE NOT COUNTED. See the module docstring.
    entries += [{"fullUrl": f"{base}/{r['resourceType']}/{r['id']}",
                 "resource": r, "search": {"mode": "include"}}
                for r in includes]

    count = int(query.get("_count", [20])[0])
    offset = int(query.get("_offset", [0])[0])
    links = [{"relation": "self", "url": _url(base, path, query)}]
    if offset + count < total:
        nxt = dict(query)
        nxt["_offset"] = [str(offset + count)]
        links.append({"relation": "next", "url": _url(base, path, nxt)})
    if offset > 0:
        prv = dict(query)
        prv["_offset"] = [str(max(0, offset - count))]
        links.append({"relation": "previous", "url": _url(base, path, prv)})

    return {"resourceType": "Bundle", "type": "searchset",
            "total": total, "link": links, "entry": entries}


def _url(base, path, query):
    parts = "&".join(f"{k}={v[0]}" for k, v in sorted(query.items()))
    return f"{base}{path}" + (f"?{parts}" if parts else "")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):
        pass

    # -- plumbing ---------------------------------------------------------
    def _send(self, code, payload, extra_headers=()):
        body = json.dumps(payload, indent=2, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/fhir+json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra_headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _unauthorised(self, detail):
        """401 with WWW-Authenticate: the client is told what to do next."""
        return self._send(401, outcome("error", "login", detail),
                          [("WWW-Authenticate",
                            'Bearer realm="fhir", error="invalid_token"')])

    def _forbidden(self, detail, principal=None, action="read",
                   rtype=None, rid=None):
        """403, and AUDITED.

        A refusal raised here never reaches `store.authorised_read`, so without
        this the audit log is blind to exactly the traffic an attacker probing
        scopes generates. Found by the demo reporting five 403s and
        `denied_attempts()` returning zero.
        """
        if principal is not None and _STATE["store"] is not None:
            _STATE["store"].audit_api_denial(
                principal, action, rtype or "-", rid, reason=detail[:200])
        return self._send(403, outcome("error", "forbidden", detail))

    def _authenticate(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise SM.TokenInvalid(
                "no Bearer token. Every FHIR request must be authenticated; "
                "there is no anonymous read path.")
        return _STATE["tokens"].verify(auth[7:])

    # -- routing ----------------------------------------------------------
    def _drain(self):
        """Read and discard the request body.

        REQUIRED BEFORE RESPONDING, and easy to miss. HTTP/1.1 keep-alive
        expects the whole request -- body included -- to be consumed before the
        next one is parsed off the same socket. Responding 405 without reading
        the body leaves those bytes in the buffer, where they are read as the
        start of the NEXT request line. The visible symptom is a
        ConnectionAbortedError in an unrelated later request, which is why this
        showed up only when the suite ran in one process rather than a test at
        a time.
        """
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/auth/token":
            return self._issue_token()
        self._drain()
        return self._send(405, outcome(
            "error", "not-supported",
            "this server is read-only; POST/PUT/DELETE on FHIR resources are "
            "not implemented"))

    def do_PUT(self):
        return self.do_POST()

    def do_DELETE(self):
        return self.do_POST()

    def do_GET(self):
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)

        if path == "/health":
            return self._send(200, {"status": "ok",
                                    "resources": _STATE["store"].count()})
        if path == "/metadata":
            return self._send(200, self._capability())

        if not path.startswith("/fhir/"):
            return self._send(404, outcome("error", "not-found",
                                           f"no route {path}"))
        try:
            token = self._authenticate()
        except SM.TokenExpired as exc:
            return self._unauthorised(str(exc))
        except SM.TokenInvalid as exc:
            return self._unauthorised(str(exc))

        principal = SM.principal_from_token(token, Principal,
                                            self.client_address[0])
        parts = path[len("/fhir/"):].split("/")
        rtype = parts[0]
        if rtype not in SEARCHABLE:
            return self._send(404, outcome(
                "error", "not-supported",
                f"resource type {rtype!r} is not served here",
                [f"{rtype}"]))

        entry = SM.scope_permits(token.get("scope", ""), rtype, "read")
        if entry is None:
            return self._forbidden(
                f"token scopes ({token.get('scope')}) do not grant read on "
                f"{rtype}. This is 403 and not 401: the credentials are valid, "
                f"so refreshing them will not help.",
                principal, "read", rtype, parts[1] if len(parts) > 1 else None)

        if len(parts) == 2 and parts[1]:
            return self._read(principal, token, entry, rtype, parts[1])
        return self._search(principal, token, entry, rtype, path, query)

    # -- operations -------------------------------------------------------
    def _read(self, principal, token, scope_entry, rtype, rid):
        bg = self.headers.get("X-Break-The-Glass", "").lower() == "true"
        reason = self.headers.get("X-Break-The-Glass-Reason")
        try:
            body = _STATE["store"].authorised_read(
                principal, rtype, rid, break_glass=bg, reason=reason)
        except AccessDenied as exc:
            # already audited by authorised_read; do not double-record
            return self._send(403, outcome("error", "forbidden", str(exc)))
        if body is None:
            return self._send(404, outcome(
                "error", "not-found", f"{rtype}/{rid} not found"))
        return self._send(200, body)

    def _search(self, principal, token, scope_entry, rtype, path, query):
        unknown = [k for k in query
                   if not k.startswith("_") and k not in SEARCHABLE[rtype]]
        if unknown:
            # FHIR's default is to IGNORE unknown parameters, which silently
            # returns a wider result set than the caller asked for. Refusing is
            # the safer reading of `handling=strict` and is the right default
            # for a clinical API: a filter that was silently dropped is a
            # privacy incident, not a usability quirk.
            return self._send(400, outcome(
                "error", "not-supported",
                f"unknown search parameter(s) {unknown} for {rtype}. Refused "
                f"rather than ignored: a silently dropped filter returns more "
                f"data than the caller asked for.", unknown))

        try:
            count = min(int(query.get("_count", ["20"])[0]), MAX_COUNT)
            offset = int(query.get("_offset", ["0"])[0])
        except ValueError:
            return self._send(400, outcome("error", "invalid",
                                           "_count and _offset must be integers"))
        if count < 0 or offset < 0:
            return self._send(400, outcome("error", "invalid",
                                           "_count and _offset must be >= 0"))

        patient = (query.get("patient") or query.get("subject") or [None])[0]
        if patient and patient.startswith("Patient/"):
            patient = patient.split("/", 1)[1]

        # THE SCOPE SEMANTIC. `patient/X.read` is confined to the launch
        # patient. A server that treats the prefix as a resource filter only
        # has handed a patient-facing app every chart in the system.
        if SM.context_patient_required(scope_entry):
            ctx = token.get("patient")
            if not ctx:
                return self._forbidden(
                    "a patient/ scope requires a launch patient context; the "
                    "token has none, so the scope grants nothing",
                    principal, "search", rtype)
            if rtype == "Patient":
                patient = ctx
            elif patient and patient != ctx:
                return self._forbidden(
                    f"token is scoped to patient {ctx} and may not search for "
                    f"patient {patient}",
                    principal, "search", rtype, patient)
            else:
                patient = ctx

        code = (query.get("code") or [None])[0]
        dates = query.get("date") or []
        date_from = date_to = None
        for d in dates:
            # FHIR date prefixes. `date=ge2024-01-01` is a lower bound; a
            # server ignoring the prefix treats it as equality and returns
            # nothing, which looks like "no data" rather than "bad query".
            if d.startswith("ge") or d.startswith("gt"):
                date_from = d[2:]
            elif d.startswith("le") or d.startswith("lt"):
                date_to = d[2:]
            elif d.startswith("eq"):
                date_from = date_to = d[2:]
            else:
                date_from = date_to = d

        if rtype == "Patient" and patient is None:
            patient = (query.get("_id") or [None])[0]

        try:
            matches, total = _STATE["store"].authorised_search(
                principal, rtype,
                patient_id=(patient if rtype != "Patient" else patient),
                code=code, date_from=date_from, date_to=date_to,
                count=count, offset=offset)
        except AccessDenied as exc:
            return self._send(403, outcome("error", "forbidden", str(exc)))

        includes = []
        for inc in query.get("_include", []):
            includes += self._resolve_include(principal, inc, matches)

        base = f"http://{self.headers.get('Host', '127.0.0.1')}"
        return self._send(200, bundle(matches, total, base=base, path=path,
                                      query=query, includes=includes))

    def _resolve_include(self, principal, spec, matches):
        """`_include=Observation:patient` -> the referenced Patients.

        De-duplicated, and each one still passes through `authorised_read`. An
        include is a read: a client that cannot read a Patient directly must
        not obtain it by asking for it as a side effect of an Observation
        search, and that is exactly the hole an unaudited include leaves.
        """
        try:
            _src, param = spec.split(":", 1)
        except ValueError:
            return []
        if param not in ("patient", "subject"):
            return []
        seen, out = set(), []
        for r in matches:
            ref = (r.get("subject") or {}).get("reference", "")
            if not ref.startswith("Patient/"):
                continue
            pid = ref.split("/", 1)[1]
            if pid in seen:
                continue
            seen.add(pid)
            try:
                body = _STATE["store"].authorised_read(principal, "Patient", pid)
            except AccessDenied:
                continue                      # audited as denied, not returned
            if body:
                out.append(body)
        return out

    def _issue_token(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, outcome("error", "invalid", "bad JSON"))
        for f in ("user_id", "role", "scope"):
            if f not in req:
                return self._send(400, outcome(
                    "error", "required", f"{f} is required"))
        tok = _STATE["tokens"].issue(
            user_id=req["user_id"], role=req["role"],
            scopes=req["scope"].split(),
            patient_context=req.get("patient"),
            panel=req.get("panel", []),
            ttl=req.get("ttl"))
        return self._send(200, {"access_token": tok, "token_type": "Bearer",
                                "expires_in": req.get("ttl",
                                                      _STATE["tokens"].ttl),
                                "scope": req["scope"],
                                **({"patient": req["patient"]}
                                   if req.get("patient") else {})})

    def _capability(self):
        return {
            "resourceType": "CapabilityStatement", "status": "active",
            "kind": "instance", "fhirVersion": "4.0.1",
            "format": ["application/fhir+json"],
            "rest": [{
                "mode": "server",
                "security": {"service": [{"coding": [{
                    "system": "http://terminology.hl7.org/CodeSystem/restful-security-service",
                    "code": "SMART-on-FHIR"}]}]},
                "resource": [
                    {"type": t, "interaction": [{"code": "read"},
                                                {"code": "search-type"}],
                     "searchParam": [{"name": p, "type": "string"}
                                     for p in sorted(params)]}
                    for t, params in sorted(SEARCHABLE.items())],
            }],
            "_note": ("Hand-built and NOT validated by the official HL7 "
                      "validator, which is a Java application. This is a "
                      "description of what the server does, not a certificate "
                      "that it conforms."),
        }


def serve(port=8086, store=None, tokens=None):
    _STATE["store"] = store
    _STATE["tokens"] = tokens or SM.TokenService(secret=b"local-dev-secret")
    httpd = HTTPServer(("127.0.0.1", port), Handler)
    print(f"serving FHIR on http://127.0.0.1:{port}/fhir")
    print("  POST /auth/token   GET /metadata   GET /health")
    return httpd


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--port", type=int, default=8086)
    a = ap.parse_args()
    import demo_api
    if a.demo:
        demo_api.main(a.port)
    else:
        demo_api.build_store()
        serve(a.port, demo_api.build_store()).serve_forever()
