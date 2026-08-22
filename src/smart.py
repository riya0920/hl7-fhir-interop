"""SMART-on-FHIR tokens: issuance, validation, expiry, and scope semantics.

WHAT THIS ADDS OVER `Principal`
--------------------------------
`store.Principal` models who is asking. It is constructed directly in Python,
which means the authorisation layer was enforcing scopes it had simply been
*told* about. Everything an attacker actually attacks -- token forgery, replay,
expiry, scope escalation -- lived outside the system entirely.

This adds the part that can be got wrong: a token is issued once, carries its
scopes and its launch context, expires, and is verified on every request. The
`Principal` is DERIVED from the verified token rather than supplied alongside
it, so a caller cannot present a narrow token and a wide principal.

THE SCOPE SEMANTIC THAT MATTERS
-------------------------------
SMART scopes look like `patient/Observation.read` and `user/Observation.read`,
and the difference is not cosmetic:

    patient/X.read   read X, RESTRICTED TO THE LAUNCH PATIENT in the token's
                     context. The scope alone grants nothing -- without a
                     `patient` context claim it is unusable, and a server that
                     treats it as "read all Observations" has just granted
                     every chart in the system to a patient-facing app.

    user/X.read      read X for everything the authenticated USER may see,
                     which is a question about the user's role and panel, not
                     about the token.

That distinction is the single most consequential thing in SMART's scope
grammar, and getting it backwards is a breach rather than a bug. It is enforced
in `context_patient_required()` and tested directly.

WHAT THIS IS NOT
----------------
Not OAuth2. There is no authorisation server, no `/authorize` redirect, no PKCE,
no client registration, no refresh tokens, no `aud` validation, no JWKS, and no
asymmetric signing -- these tokens are HMAC-signed with a local secret, which
authenticates nothing about the client. There is no consent screen, and no
`launch/patient` handshake with an EHR. A real deployment uses a real IdP, and
the reason to write this is to have the scope semantics somewhere they can be
tested, not to have an auth server.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

DEFAULT_TTL_SECONDS = 900          # 15 minutes


class TokenError(Exception):
    """Base for anything that makes a token unusable."""


class TokenExpired(TokenError):
    pass


class TokenInvalid(TokenError):
    pass


class InsufficientScope(TokenError):
    """Authenticated, but not permitted. This is a 403, not a 401.

    The distinction is not pedantry: a 401 tells the client to obtain
    credentials and retry, so returning it for a scope failure sends a
    well-behaved client into a token-refresh loop it can never satisfy.
    """


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class TokenService:
    """Issue and verify signed bearer tokens.

    HMAC over a compact JSON body. Not a JWT -- no `alg` header, deliberately:
    the `alg: none` confusion attack exists because JWT lets the TOKEN choose
    the verification algorithm. Here the server chooses, because there is only
    one, and a token cannot say otherwise.
    """

    def __init__(self, secret=None, ttl=DEFAULT_TTL_SECONDS, clock=None):
        self.secret = (secret or secrets.token_bytes(32))
        if isinstance(self.secret, str):
            self.secret = self.secret.encode()
        self.ttl = ttl
        self.clock = clock or time.time
        self.revoked = set()

    def _sign(self, payload_b64):
        return _b64(hmac.new(self.secret, payload_b64.encode(),
                             hashlib.sha256).digest())

    def issue(self, *, user_id, role, scopes, patient_context=None,
              panel=(), ttl=None):
        now = int(self.clock())
        body = {
            "sub": user_id, "role": role, "scope": " ".join(scopes),
            "iat": now, "exp": now + (ttl if ttl is not None else self.ttl),
            "jti": secrets.token_hex(8),
            "panel": sorted(panel),
        }
        if patient_context:
            # SMART returns launch context alongside the token, as a separate
            # parameter rather than inside the scope string. Modelled the same
            # way: `patient/*.read` says WHAT, `patient` says WHICH.
            body["patient"] = patient_context
        payload = _b64(json.dumps(body, sort_keys=True).encode())
        return f"{payload}.{self._sign(payload)}"

    def verify(self, token):
        if not token or "." not in token:
            raise TokenInvalid("malformed token")
        payload, sig = token.rsplit(".", 1)
        expected = self._sign(payload)
        # constant-time: a timing oracle on a signature check is a forgery
        # oracle given enough attempts
        if not hmac.compare_digest(sig, expected):
            raise TokenInvalid("signature does not verify")
        try:
            body = json.loads(_unb64(payload))
        except Exception as exc:                       # noqa: BLE001
            raise TokenInvalid("payload is not readable") from exc
        if body.get("jti") in self.revoked:
            raise TokenInvalid("token has been revoked")
        if int(self.clock()) >= body.get("exp", 0):
            raise TokenExpired(
                f"token expired at {body.get('exp')}; a short TTL is the only "
                f"thing limiting the blast radius of a leaked bearer token")
        return body

    def revoke(self, token_or_jti):
        jti = token_or_jti
        if "." in token_or_jti:
            jti = json.loads(_unb64(token_or_jti.rsplit(".", 1)[0]))["jti"]
        self.revoked.add(jti)
        return jti


# ---------------------------------------------------------------------------
# scope semantics
# ---------------------------------------------------------------------------

def parse_scopes(scope_string):
    out = []
    for s in (scope_string or "").split():
        if "/" not in s or "." not in s:
            continue
        prefix, rest = s.split("/", 1)
        resource, _, access = rest.partition(".")
        out.append({"prefix": prefix, "resource": resource, "access": access,
                    "raw": s})
    return out


def scope_permits(scopes, resource_type, access="read"):
    """Does any scope cover this resource and this access level?

    `*` matches any resource type. Access is checked by containment rather than
    equality because SMART v2 writes `.rs` / `.cruds`, and a `read` request is
    satisfied by a scope granting `read` OR by v2's `r`.
    """
    for s in parse_scopes(scopes) if isinstance(scopes, str) else scopes:
        if isinstance(s, str):
            s = parse_scopes(s)[0] if parse_scopes(s) else None
            if s is None:
                continue
        if s["resource"] not in ("*", resource_type):
            continue
        a = s["access"]
        if a in ("*", access) or (access == "read" and a in ("rs", "cruds", "r")):
            return s
    return None


def context_patient_required(scope_entry):
    """Does this scope confine the request to the token's launch patient?

    THE SEMANTIC THIS FILE EXISTS FOR. `patient/Observation.read` is not "read
    Observations"; it is "read Observations FOR THE PATIENT IN CONTEXT". A
    server that treats the `patient/` prefix as a resource filter only, and
    forgets the context restriction, has granted a patient-facing app every
    chart in the system while appearing to enforce a narrow scope.
    """
    return scope_entry is not None and scope_entry["prefix"] == "patient"


def principal_from_token(body, principal_cls, source_ip="127.0.0.1"):
    """Build the Principal FROM the verified token.

    Derived, never supplied. If the caller could pass a principal alongside a
    token, the token would be decoration: present a narrow token and a wide
    principal and the authorisation layer reads the principal.
    """
    return principal_cls(
        user_id=body["sub"],
        role=body["role"],
        patient_id=body.get("patient"),
        panel=body.get("panel", ()),
        source_ip=source_ip,
    )
