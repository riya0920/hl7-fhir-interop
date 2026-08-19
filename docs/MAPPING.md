# v2 → FHIR mapping specification

The document an interop engineer actually produces. Every field that is mapped
is listed; every awkward case is **decided and justified** rather than left to
whoever next reads the code.

Scope: ADT^A01 / A02 / A03 / A08 and ORU^R01, HL7 v2.5.1 → FHIR R4.

---

## Encoding

Delimiters are read from **MSH-1 and MSH-2 of each message**, never assumed.
`|^~\&` is the convention, not the standard — the standard is "whatever MSH
declares". A parser with hard-coded delimiters meets a sender that uses `#`
eventually.

Escape sequences are resolved **after** splitting on delimiters:

| sequence | resolves to |
|---|---|
| `\F\` | field separator |
| `\S\` | component separator |
| `\T\` | subcomponent separator |
| `\R\` | repetition separator |
| `\E\` | escape character |
| `\Xdd\` | hex-encoded byte(s) |

Order matters twice. Unescaping *before* splitting turns a literal `\F\` into a
`|` that then splits the field in half — corrupting the message into one that
still parses, which is the worst class of bug. And `\E\` must be resolved
**last**, or the backslash it produces re-triggers the other rules.

---

## Patient (from PID)

| v2 | FHIR | notes |
|---|---|---|
| PID-3.1 | `Patient.identifier.value` | |
| PID-3.4 | `Patient.identifier.system` | assigning authority → `urn:oid:{auth}` |
| PID-3.5 | `Patient.identifier.type` | fixed to `MR` for this feed |
| PID-5.1 | `Patient.name.family` | |
| PID-5.2, 5.3 | `Patient.name.given[]` | |
| PID-7 | `Patient.birthDate` | TS truncated to a date |
| PID-8 | `Patient.gender` | see below |
| PID-11 | `Patient.address` | line / city / state / postalCode |
| PID-13.1 | `Patient.telecom` | system `phone` |
| Z* | `Patient.extension` | raw passthrough |

### Decided: MRN without an assigning authority

**An MRN with no assigning authority is a number, not an identifier.** Two
hospitals both have an MRN 1234567.

**Decision:** where PID-3.4 is absent, fall back to a configured default
namespace **and record a warning against the message**. Emitting a system-less
identifier is not acceptable: it makes downstream patient matching unsafe in a
way nobody notices until a merge goes wrong.

**Rejected alternative:** reject the message. Too aggressive — the identifier is
usable within a single-sender deployment, and the warning makes the assumption
auditable.

### Decided: PID-8 legacy sex codes

v2 allows `M`, `F`, `O`, `U`, `A` (ambiguous), `N` (not applicable). FHIR
`administrativeGender` allows only `male`, `female`, `other`, `unknown`.

| PID-8 | gender | extension |
|---|---|---|
| M / F | male / female | — |
| O | other | — |
| U | unknown | — |
| **A** | other | original code preserved |
| **N** | other | original code preserved |

`A` and `N` both collapse to `other`, which **loses information**, so the
original code is preserved in an extension and a warning is recorded. This also
keeps *administrative gender* distinct from *clinical sex* — different concepts
that v2 conflates in one field and that FHIR separates for good reasons.

---

## Encounter (from PV1)

| v2 | FHIR |
|---|---|
| PV1-19 | `Encounter.identifier` (visit number), and the resource id |
| PV1-2 | `Encounter.class` (I→IMP, O→AMB, E→EMER) |
| PV1-3 | `Encounter.location.display` |
| PV1-44 | `Encounter.period.start` |
| PV1-45 | `Encounter.period.end` |
| MSH-9.2 | `Encounter.status` (A01→in-progress, A03→finished) |

Where PV1-19 is absent the message control id is used as the key, which is a
**degraded mode**: two messages for the same visit then produce two encounters.
It is preferable to dropping the encounter, and it is why PV1-19 is the first
thing to chase with a new trading partner.

---

## Observation (from OBX)

| v2 | FHIR |
|---|---|
| OBX-3.1 / 3.2 / 3.3 | `Observation.code.coding` (code / display / system) |
| OBX-2 = NM | `valueQuantity` |
| OBX-2 = CE | `valueCodeableConcept` |
| OBX-6 | `valueQuantity.unit` |
| OBX-7 | `referenceRange.text`, parsed to `low`/`high` where it is `n-m` |
| OBX-8 | `Observation.interpretation` |
| OBX-11 | `Observation.status` (F→final, P→preliminary, C→corrected) |
| OBX-14 | `Observation.effectiveDateTime` |

### Decided: OBX-8 disagrees with OBX-7

*The value is inside the reference range the sender supplied, but OBX-8 says H.
What do we emit?*

**Decision: emit the sender's flag, unchanged. Do not recompute.**

Their laboratory knows things the receiver does not: which analyser produced the
result, which reference population applies, whether a delta check against a
prior value fired, and whether the range carried in the message is the one their
system actually applied. It is entirely possible for a value inside a printed
range to be flagged correctly.

A receiver that silently "corrects" a laboratory's flag is manufacturing a
clinical assertion it has no basis for. **We do not own the clinical truth.**

The disagreement is nonetheless real information, so it is **counted and
reported** for human review rather than resolved silently in either direction.

---

## Z-segments

**Policy: preserve, never drop.** Each Z-segment becomes an extension on the
Patient (or Encounter) carrying the raw segment text.

A Z-segment is where a site puts the thing its own workflow depends on —
self-pay status, case-manager assignment, a risk flag. Silently discarding it is
data loss that surfaces six months later as "our report is missing half its
rows", by which time nobody connects it to the interface.

**Rejected alternative:** map known Z-segments to typed extensions. Correct, and
requires a per-trading-partner agreement for each one. Raw passthrough preserves
the data today and does not pretend to understand it.

---

## Message-level policy

| situation | response | rationale |
|---|---|---|
| unparseable | **NAK (AR)** + dead letter with full original bytes | a dead letter that has been parsed, normalised or truncated cannot be replayed, and replay is the only reason to keep it |
| partially valid | **ACK (AA)**, accept valid segments, record warnings | discarding a valid admit over one malformed optional segment costs more than a partial record; a rejected message needs a human while the sender has moved on |
| mapping error | **ACK (AE)** + dead letter | the sender should know it failed, and we should keep it |
| duplicate MSH-10 | **ACK (AA)**, do nothing | senders retry when an ACK is slow, so duplicates are normal traffic; NAKing makes them retry harder |
| A08 before A01 | **upsert anyway**, flag as out-of-order | see below |

### Decided: out-of-order A08

*An A08 update arrives for a patient we have never seen.*

**Decision: upsert the patient and record the message as out-of-order.**

**Rejected alternative:** buffer the update until the admit arrives. That means
holding clinical data in a queue with a timeout nobody tunes, and losing it when
the admit never comes — which happens routinely, because feeds get replayed from
the middle after an outage.

**The cost, stated:** a patient record can be created from an update, so it may
be missing fields an A01 would have carried. `pending_encounter` records these
so the gap is auditable rather than invisible.

### Replay safety

Replay is idempotent **because the control-id ledger rejects duplicates**, not
because the replay code is careful. That ordering matters: idempotency has to
live in the ingestion path, or the first person to replay a queue by hand
double-applies everything in it.

---

## Not done

- **No official FHIR validator report.** The HL7 validator is a Java application
  and is not run here. The resources are hand-built against the R4 spec and are
  **not certified as conformant** — no profile, no `meta.profile`, no
  terminology-server validation of the codings. Claiming validation would be an
  overclaim.
- **No ORM, no SIU, no DFT, no MDM**, and no A02 transfer handling beyond status.
- **No patient merge (A40)**, which is the hardest ADT message and the one most
  likely to corrupt a downstream record.
- **No OBX sub-ID grouping**, so multi-component results are flat.
- **No character-set negotiation** (MSH-18); UTF-8 is assumed.
