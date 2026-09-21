# HL7 v2 to FHIR Interop Service

## What it is

Hospitals still send most of their data as **HL7 v2** messages: old, pipe-separated
text (admissions, discharges, lab results) sent over a plain TCP link called
**MLLP**. Newer apps want **FHIR**: clean JSON resources (Patient, Encounter,
Observation) behind a web API.

This service sits in the middle. It receives v2 messages, parses them (including
the messy ones real feeds send), turns them into FHIR R4 resources, stores them,
and serves them through a FHIR API with access control.

Every read of patient data is logged in an audit log the app itself cannot edit.
It also matches duplicate patient records (an MPI, "master patient index") and
tracks the disclosures a patient has a legal right to see.

## What we did

1. **Built MLLP over real sockets**: a byte-level framer that copes with messages
   split or joined across reads, and sends ACKs (accept) or NAKs (reject).
2. **Wrote a v2 parser by hand** and tested it on 15 "nasty" messages: escapes,
   Z-segments (site-specific extras), missing fields, duplicates, out-of-order
   updates, bad headers.
3. **Mapped v2 to FHIR R4**, with the hard calls written down in `docs/MAPPING.md`.
4. **Added access control and an append-only audit log**: patients, providers and
   admins get different rights, with an audited "break-the-glass" emergency path.
5. **Handled patient merges (A40)**: chained merges, idempotent replays, and undo.
6. **Built a FHIR REST API** with SMART-style tokens (scopes, expiry, revocation),
   search, paging and `_include`.
7. **Built patient matching**: Fellegi-Sunter scoring, parameters learned from the
   data with EM (no labels), four blocking passes, and a guard against chaining
   many people into one "super-patient".
8. **Built the accounting of disclosures** under 45 CFR 164.528, including the
   60-day deadline and fee rules.
9. **Checked every resource** against the `fhir.resources` R4B models, the official
   HL7 Java validator, and `python-hl7` as a second parser.

Work was done in several passes. Each pass closed gaps the last one listed, and
several found real bugs.

## Results

**Feed and parser**

- Golden checks on the 15-message corpus: **12 of 12** pass.
- Bad messages get a NAK and go to a dead-letter store with the full original.
- Replaying a queue is safe: duplicates are rejected by control id.
- 15 messages round-trip in about 30 ms. This is a correctness demo, not a
  benchmark (one core, loopback, in-memory SQLite).
- Cross-check against `python-hl7` on 12 messages: **0 disagreements**.

**Conformance**

| check | resources | errors | warnings |
|---|---|---|---|
| `fhir.resources` R4B models | 28 | **0** | |
| official HL7 validator | 28 | **0** (was 24) | **5** (was 34) |

The 5 warnings left all say "observation should have a performer". The feed does
not send that field (OBX-16), so filling it would be making data up.

**Access and audit**

- N reads give exactly N audit records, denials included.
- `UPDATE` and `DELETE` on the audit log are blocked by database triggers.
- Every deny case in the access matrix is tested. Admin gets **no** clinical or
  demographic access.

**Patient matching**

| | default | EM + old thresholds | EM + FS thresholds |
|---|---|---|---|
| precision | 1.0000 | 1.0000 | 1.0000 |
| recall | 0.8553 | 0.8994 | **0.9308** |

- EM recovered planted parameters with no labels. Worst error: **0.019**.
- Blocking recall: **0.9308** with one pass, **1.0000** with four (481 vs 3,282
  candidate pairs).

**Tests:** 191 (`-m "not slow"` skips the ones that need the Java validator).

**Bugs found by testing (and fixed)**

- A test fixture put the visit number in the wrong PV1 field (hand-counted pipes),
  so discharges updated the wrong encounter.
- A patient with no name got an empty `name` entry, which is invalid FHIR. The
  106 tests at the time could not catch it: they compared the mapper to its own
  output.
- Local hospital codes were wrapped as `urn:oid:MAIN_HOSP`, which is not an OID
  (12 of 28 resources). One test was pinning this bug.
- Extensions used `example.org` URLs, which can never resolve (9 of 28).
- The lab's own label ("GLUCOSE") was put in LOINC's display field.
- A value like `NEG` was sent as a code with no code system.
- Denials made at the API layer were not audited: 5 refusals, 0 audit records.
- A `405` reply left the request body in the socket, which broke the next request.
- Research disclosures with no protocol were grouped together into one summary.

## Key decisions and why

**Keep the lab's abnormal flag, even when it disagrees with the range.**
The lab knows its analyser and population. We do not own the clinical truth, so
we pass the flag through and count the disagreement for a human to look at.

**Upsert an update that arrives before its admit.**
Buffering holds clinical data in a queue with a timeout nobody tunes. We store it
and mark it `pending_encounter` so the gap is visible.

**Put duplicate checks in the ingestion path.**
The fix for a pile of dead letters is to replay them. That is only safe if the
system itself rejects repeats.

**Admin has no clinical access at all.**
Running IT and seeing charts are different rights. If a job needs clinical data,
the role is wrong and should be redesigned, not given a hidden exception.

**Provide break-the-glass, but make it costly.**
A system that cannot be overridden gets bypassed with shared logins. So it needs a
reason, raises a flag, and every use is listed for review.

**Merges never delete, and can be undone.**
Wrong merges happen and put one person's allergies on another's chart. The merge
records what it moved, so it can be reversed without restoring a backup.

**The `patient/` scope limits which patient, not which resource type.**
Treating it as a type filter would hand one patient's app every chart in the
system while still returning 200.

**Refuse unknown search parameters.**
FHIR's default is to ignore them, which quietly returns more data than asked for.
For clinical data that is a privacy problem.

**Three matching outcomes, not two.**
Scores in the middle go to a human. A false link is worse and harder to undo than
a missed one, so the thresholds are set apart on purpose.

**Tests check the mechanism, not the number.**
An early EM result flipped direction when the test population changed. The test
now checks that thresholds move with the parameters, not which way.

## Limits

- No real OAuth2 server: tokens are HMAC-signed with a local secret, no PKCE,
  refresh tokens or client registration.
- Base R4 only: no US Core profiles, no terminology server, no check of clinical
  correctness.
- The API is read-only: no writes, history, ETags, `_sort`, chained search or TLS.
  Paging is by offset.
- EM assumes fields are independent, which they are not. Blocking uses Soundex,
  which is weak for non-English names. Closure limits are hand-set policy numbers.
- Only ADT and ORU messages: no ORM, SIU, DFT or MDM.
- No patient-facing output for the disclosure accounting, and no identity checks.
- In-memory SQLite, single-threaded ingestion.

## How to run

```bash
python run_demo.py              # MLLP feed -> parse -> map -> store -> search -> audit
python serve.py --demo          # the FHIR API and every refusal
python serve.py                 # serve FHIR on :8086
pip install -r requirements.txt # only needed for the checks below
python run_em.py                # estimate matching parameters -> docs/
python validate_conformance.py  # R4B check + python-hl7 cross-check -> docs/
python run_hl7_validator.py     # official HL7 validator (needs Java, see TOOLCHAIN.md)
python -m pytest tests -q       # 191 tests; add -m "not slow" to skip the validator
```

The core demo runs offline in about 1 second on the standard library alone.

Full write-ups: [MAPPING](docs/MAPPING.md) ·
[CONFORMANCE_AUDIT](docs/CONFORMANCE_AUDIT.md) ·
[HL7_VALIDATOR_REPORT](docs/HL7_VALIDATOR_REPORT.md) ·
[EM_PARAMETERS](docs/EM_PARAMETERS.md) · [TOOLCHAIN](TOOLCHAIN.md)

## Layout

```
src/mllp.py                 MLLP framing, server, client
src/hl7v2.py                v2 parser, escapes, ACK/NAK
src/mapper.py               v2 -> FHIR R4
src/store.py                storage, access control, append-only audit log
src/ingest.py               NAK, dedupe, out-of-order, replay, merge
src/merge.py                A40 merge and unmerge
src/feed.py                 the 15-message test corpus
src/smart.py                tokens and scopes
src/mpi.py                  Fellegi-Sunter matching
src/em.py                   EM parameter estimation and thresholds
src/blocking.py             blocking passes, super-patient guard
src/narrative.py            human-readable resource text
src/disclosures.py          accounting of disclosures
src/disclosure_requests.py  60-day clock, fee rule, research summary
serve.py                    FHIR REST API
conformance/                definitions for the two v2 extensions
```
