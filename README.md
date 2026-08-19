# SE-1 — HL7 v2 → FHIR interop service (~50% build)

Real MLLP over TCP, a hand-rolled v2 parser that survives the mess, FHIR R4
resources, and a PHI access audit log the application cannot write around.

```bash
python run_demo.py         # MLLP feed -> parse -> map -> store -> search -> audit
python -m pytest tests -q  # 50 tests
```

Offline, ~1 second. No dependencies outside the standard library.

---

## The five things worth reading

### 1. MLLP is implemented, not skipped

`<0x0B> message <0x1C><0x0D>` over real sockets, with synchronous in-band ACKs.
The framing is a **byte-buffer state machine**, not a read loop, because MLLP is
a *stream* protocol:

- one `recv()` is not one message — it can be half a message, or two, or one and
  a half. Code that assumes otherwise works in testing and fails under load,
  which is the worst possible failure schedule.
- there is no length prefix, so the end block is the only signal a message
  finished.
- `test_framer_handles_split_and_coalesced_reads` feeds two messages split at
  **every possible byte boundary** and asserts the framer is indifferent to all
  of them.
- an unbounded message without an end block is refused rather than buffered
  forever.

15 messages round-tripped in ~30 ms including ACK wait. That is a **correctness
demo, not a benchmark** — single core, loopback, in-memory SQLite, no
concurrency.

### 2. Real v2 mess, handled

The golden corpus is 15 messages, each reproducing something an interface engine
meets in its first month. **12/12 golden checks pass.**

| case | what it proves |
|---|---|
| `escaped_characters` | `\T\`→`&` and `\S\`→`^` resolved **after** delimiter splitting |
| `z_segments` | 2 Z-segments preserved in extensions, never dropped |
| `sparse_pid` | no name, no DOB, no sex, no assigning authority → doesn't crash, warns |
| `legacy_sex_code` | PID-8 `A` → `other` + original code preserved in an extension |
| `repeated_identifiers` | `~` repetition separator honoured |
| `oru_multiple_obx` | 4 OBX, mixed NM/CE, units, ranges parsed to low/high, flags |
| `flag_disagrees_with_range` | OBX-8 `H` on an in-range value |
| `A08_before_A01` | update for an unseen patient → upserted |
| `duplicate_A01` | same MSH-10 → idempotently ignored |
| `malformed_no_msh` / `malformed_short_msh` | NAK (AR) + dead letter with full original |
| `A40_merge` / `A40_chained` | patient merge, including a chained merge |

MSH field numbering is preserved correctly — MSH-1 *is* the field separator and
MSH-2 *is* the encoding characters, so a naive split shifts every later field by
one.

### 3. The interop judgement calls, decided in [`docs/MAPPING.md`](docs/MAPPING.md)

**OBX-8 says H but the value is inside OBX-7's range.** We emit the sender's
flag unchanged and do not recompute. Their lab knows their analyser, their
reference population, whether a delta check fired, and whether the range in the
message is the one actually applied. A receiver that silently "corrects" a
laboratory's flag is manufacturing a clinical assertion it has no basis for —
**we do not own the clinical truth.** The disagreement is counted and surfaced
for a human instead.

**A08 arrives before its A01.** Upsert anyway. Buffering means holding clinical
data in a queue with a timeout nobody tunes, and losing it when the admit never
arrives — which happens routinely, because feeds get replayed from the middle
after an outage. The cost is stated: a record can be created from an update, so
`pending_encounter` makes the gap auditable.

**400 dead letters after a source-system upgrade.** Sample, classify, fix the
parser or renegotiate the spec, then **replay** — and replay is safe because the
control-id ledger rejects duplicates. That ordering is the trap: idempotency has
to live in the ingestion path, or the first person to replay a queue by hand
double-applies everything in it. `test_replay_is_idempotent` proves it.

### 4. The PHI audit log, and admin with no clinical access

Every read of clinical data produces **exactly one** audit record: who, what,
when, from where, under which role, and the outcome — including denials, which
are often the interesting ones.

- `authorised_read()` is the **only** path to a stored resource and writes the
  audit record itself, rather than trusting each call site to remember.
- `test_audit_completeness_every_read_is_logged` is instrumented proof: N reads
  → exactly N records.
- searches audit **each returned resource individually**, because "they ran a
  search" is not an answer to "who saw this patient".
- the log is **append-only, enforced by SQLite triggers**.
  `test_audit_log_cannot_be_modified_or_deleted` proves `UPDATE` and `DELETE`
  both raise. A log the application can write around is not an audit log, it is
  a table.

The authorisation matrix, with every deny case proven:

| principal | target | result |
|---|---|---|
| patient | own record | **allow** |
| patient | another patient | **deny** |
| patient | another's Observation | **deny** |
| provider | panel patient | **allow** |
| provider | off-panel patient | **deny** |
| **admin** | clinical data | **deny** |
| **admin** | demographics | **deny** |

**Admin has no clinical access at all.** Administrative privilege and clinical
privilege are different axes; conflating them is how "IT can see everyone's
chart" happens. When a real administrator pushes back, the answer is *minimum
necessary*: if the job needs clinical data, the **role** is wrong and needs
redesigning — an exception grant is invisible to the next reviewer, a role is
not.

**Break-the-glass** exists because a system that cannot be overridden in an
emergency gets overridden by other means — shared logins, borrowed badges, the
chart printed and left on a desk. So it is provided and made expensive: a
mandatory reason (blank is refused), a loud flag, and a query listing every use
for review. It does **not** promote an admin — emergency access is a clinical
override, and letting it through for administrators would make it a documented
backdoor rather than a safety valve.

### 5. A40 patient merge — the hardest message in the feed

Every other ADT message adds or updates a record. **A40 says "these two records
were always the same person"** and asks a downstream system to rewrite history.
Everything that makes distributed data hard arrives at once.

```
merges applied: 2, clinical resources re-pointed: 2
  pat-3000003 -> pat-1000001  (1 resource moved)
  pat-4000004 -> pat-1000001  (1 resource moved)
```

**Nothing is deleted.** The loser is marked `active: false` with a FHIR
`Patient.link` of type `replaced-by`; the survivor gains a reciprocal
`replaces`. Merges are sometimes *wrong*, and a merge that destroys the loser
destroys the evidence needed to undo it.

**Merges chain, and resolution follows to the end.** A merged into B on Monday,
B into C on Tuesday:

```
resolve(pat-4000004) -> pat-1000001
resolve(pat-3000003) -> pat-1000001
```

A system that follows one hop returns a patient that no longer exists. Cycles
(operator error, or an out-of-order replay) **raise** rather than loop — silently
breaking out would return an arbitrary member of the cycle, which is worse than
failing.

**Retired identifiers stay on the survivor** (`['3000003', '4000004']`, marked
`use: old`). Outside systems keep sending the old MRN for years; dropping it
means every one of those messages fails to match.

**Idempotent**, because feeds get replayed: `already_applied=True, moved=0`.

**And unmerge is implemented**, which is a design position rather than a
feature. Merging two patients who are not the same person puts one person's
allergies on another person's chart — a patient-safety event whose recovery path
cannot be *"restore last night's backup"*, since that discards every legitimate
change since. It is reversible **only because the merge recorded what it moved**
instead of mutating in place and forgetting.

PID-3 carries the survivor and MRG-1 the record being retired. Getting them the
wrong way round merges the wrong direction and is undetectable from the data
afterwards, so `test_a40_parses_survivor_from_pid_and_loser_from_mrg` pins it.

---

## A bug the golden corpus caught

`A03 discharge → encounter status finished` failed on the first run — and the
**fixture was wrong, not the code**. I hand-counted a run of eleven empty pipes
in PV1 and put the visit number at PV1-18 instead of PV1-19, so every encounter
was keyed by message control id rather than visit number, and the discharge
updated a different resource than the admit had created.

Hand-counting pipes is exactly how people get v2 wrong. Segments are now built
by explicit field number (`feed.seg("PV1", {19: "V0001", 45: "..."})`), which
makes that entire class of error impossible.

## What is missing (the other 80%)

- **No portal.** The spec asks for a patient/provider/admin web UI consuming the
  FHIR API. The **authorisation and audit layer** it would sit on is built and
  tested; the UI is not, and neither is OAuth2/OIDC — `Principal` is constructed
  directly, so SMART scopes are *modelled and enforced in shape* but there is no
  token issuance, validation, or expiry.
- **No official FHIR validator report.** The HL7 validator is a Java
  application. Resources are hand-built against R4 and are **not certified
  conformant** — no profiles, no `meta.profile`, no terminology-server checks.
  The spec asks for the validator output with warnings annotated; that is
  genuinely absent, not approximated.
- **No HTTP API.** Search is a Python method with paging and Bundle-shaped
  results, not an HTTP endpoint, so there are no real FHIR search-parameter
  semantics (`_include`, `_sort`, chained params, `_summary`).
- **No ORM / SIU / DFT / MDM**, no OBX sub-ID grouping, no MSH-18 character-set
  negotiation.
- **Merge has no probabilistic matching.** A40 is applied when a source system
  tells us to merge. Deciding *whether* two records are the same person —
  the actual hard problem, and where an MPI lives — is not attempted.
- **In-memory SQLite, single-threaded ingestion.** No persistence, no
  backpressure, no connection pooling, and the throughput number above measures
  loopback round-trips rather than sustained parse+map rate.
- **No accounting-of-disclosures export.** The audit log answers "who viewed
  patient X", which is the operational question; a HIPAA accounting of
  disclosures is a narrower and different artefact (it covers disclosures
  *outside* treatment, payment and operations), and knowing that boundary exists
  is not the same as having implemented it.

## Files

| path | what |
|---|---|
| `src/mllp.py` | framing state machine, threaded server, synchronous client |
| `src/hl7v2.py` | parser, escaping, ACK/NAK construction |
| `src/mapper.py` | v2 → FHIR R4, with the awkward cases decided |
| `src/store.py` | resources, ledger, dead letters, authz, append-only audit log |
| `src/ingest.py` | message-level policy: NAK, dedupe, out-of-order, replay, merge |
| `src/merge.py` | A40: chained resolution, cycle detection, idempotency, unmerge |
| `src/feed.py` | the golden corpus of nasty messages |
| `docs/MAPPING.md` | the mapping specification |
| `tests/test_interop.py` | 50 tests |
