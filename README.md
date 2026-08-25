# SE-1 — HL7 v2 → FHIR interop service — working system, 9 known gaps

Real MLLP over TCP, a hand-rolled v2 parser that survives the mess, FHIR R4
resources, and a PHI access audit log the application cannot write around.

```bash
python run_demo.py         # MLLP feed -> parse -> map -> store -> search -> audit
python serve.py --demo     # the FHIR API, and every refusal
python serve.py            # serve FHIR on :8086
python -m pytest tests -q  # 191 tests (add -m 'not slow' to skip the validator)
python run_em.py                # estimate m/u from the data -> docs/
python run_hl7_validator.py     # official HL7 validator -> docs/
python validate_conformance.py  # R4B validation + v2 cross-check -> docs/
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

## A FHIR REST API, and the four things that are easy to get subtly wrong

`serve.py` + `src/smart.py`. Closes two named gaps: *"no HTTP API … so there
are no real FHIR search-parameter semantics"* and *"no token issuance,
validation, or expiry"*.

### 1. `patient/` is a context restriction, not a resource filter

`patient/Observation.read` does **not** mean "read Observations". It means
"read Observations *for the patient in the token's launch context*". A server
that treats the prefix as a resource filter has handed a patient-facing app
every chart in the system — while appearing to enforce a narrow scope, and
while returning 200.

```
GET /fhir/Observation?patient=pat-1000001   (token context = pat-1000001) -> 200, total 5
GET /fhir/Observation?patient=pat-2000002   (another patient)             -> 403
```

A `patient/` scope with **no** context claim grants nothing at all, rather than
everything — which is the failure direction that matters.

The `Principal` is **derived from the verified token**, never passed alongside
it. A caller able to supply both would present a narrow token and a wide
principal, and the token becomes decoration.

### 2. `_include`d resources must not count toward `total`

`total` is the number of **matches**. Counting includes inflates it, and a
client paging on `total` walks off the end of a result set that was never that
long. Every entry carries `search.mode`, so the caller can tell what it asked
for from what came along with it:

```
GET /fhir/Observation?_include=Observation:patient  ->  total 5, entries {match: 3, include: 1}
```

An include is a **read**: each one still goes through `authorised_read`, so a
client that cannot read a Patient directly cannot obtain one as a side effect
of an Observation search.

### 3. A `next` link only when there is a next page

A `next` link that returns an empty Bundle is a client-side infinite loop in
every naive implementation, and naive is the common case. Tested by walking
every page and asserting nothing repeats or goes missing.

### 4. Errors are `OperationOutcome`; 401 is not 403

FHIR specifies an error resource, and a client written against the spec parses
it. `{"error": "..."}` forces every consumer to special-case it, which is how
error handling ends up untested on the path that matters.

| situation | status | why |
|---|---|---|
| no / expired / forged / revoked token | **401** + `WWW-Authenticate` | get credentials and retry |
| valid token, insufficient scope | **403** | refreshing cannot help |
| unknown search parameter | **400** | refused, not ignored — see below |

FHIR's default is to *ignore* unknown search parameters, which silently returns
a wider result set than the caller asked for. This refuses them: for a clinical
API a silently dropped filter is a privacy incident, not a usability quirk.

### The token layer

HMAC-signed, expiring, revocable, with the launch context as a separate claim
from the scope string — `patient/*.read` says *what*, `patient` says *which*.
Deliberately **not** a JWT: the `alg: none` confusion attack exists because JWT
lets the token choose its own verification algorithm. Here the server chooses,
because there is only one.

### Two bugs found by building it

- **API-layer denials were not audited.** `authorised_read` audits every
  refusal it makes, but a request rejected higher up by a scope check never
  reaches it. The demo made this visible: five 403 responses and
  `denied_attempts()` returning **zero**, while the demo's own narration
  claimed denied reads were audited. An attacker probing scopes produces
  exactly that traffic and nothing else, so the log was blind to the
  reconnaissance and would have recorded only the successful access at the end
  of it. `Store.audit_api_denial` closes it.
- **`405` responses corrupted the connection.** Refusing a write without
  reading its request body left those bytes in the socket buffer, where they
  were parsed as the start of the *next* request. The symptom was a
  `ConnectionAbortedError` in an unrelated later test — visible only when the
  suite ran in one process rather than a test at a time.

## Probabilistic matching — the actual hard problem

`src/mpi.py`. The previous gap list said it: *"Deciding **whether** two records
are the same person — the actual hard problem, and where an MPI lives — is not
attempted."*

**Fellegi-Sunter, not a similarity score.** The naive approach thresholds field
similarity and throws away the only thing that makes matching tractable: *how
surprising an agreement is.* Two records agreeing on "Smith" is weak evidence;
agreeing on "Oyelaran" is strong evidence — and that difference is a property of
the **population**, not of the comparison.

So `u` is estimated **per value**, not per field. Agreeing on a surname held by
4% of people is worth ~4.6 bits; one held by 0.01% is worth ~13. A single
field-level `u` averages those and systematically under-weights the rare
agreements that actually identify people.

Sex agreement is worth **about one bit** — `u` is 0.5, so it agrees half the time
by chance. A field can match perfectly and carry almost no information, which is
exactly what a similarity score gets wrong.

**A missing field contributes zero, not a penalty.** A blank is an absence of
evidence; scoring it as disagreement punishes incomplete records, which are
precisely the ones an MPI most needs to match.

### Three outcomes, not two

| score | decision |
|---|---|
| >= 12 bits | auto-link |
| 2-12 bits | **clerical review** |
| <= 2 bits | auto-non-link |

The middle band is Fellegi-Sunter's real contribution, and the thresholds are
**asymmetric on purpose**:

- **False link** — two patients' records merge. One person's allergies and
  medications now appear on another's chart. A patient-safety event, and very
  hard to unpick (`merge.unmerge()` exists because it happens).
- **False non-link** — one person has two charts, and a clinician may act on
  half a history.

Both are harmful; the first is worse and harder to reverse. A system that
collapses the grey band into a binary is choosing which error to make silently.

**Blocking recall is the ceiling on matching recall**, and there is a test that
demonstrates it: a one-letter typo in the surname puts a pair in different
blocks, they are never compared, and no scoring improvement can recover them.
Real MPIs run several independent blocking passes; this runs one, and says so.

## Accounting of disclosures — a different artefact, not a report

`src/disclosures.py`. The audit log records **access**: every read, by anyone.
An accounting of disclosures is a **patient's right** under 45 CFR 164.528, and
it deliberately excludes the overwhelming majority of access — treatment,
payment and operations, disclosures to the individual, incidental ones, and
those under a signed authorisation.

That is why it cannot be built by filtering the audit log: **purpose of use
cannot be inferred from a read**. `record()` therefore *requires* a purpose and
refuses without one, and refuses an unrecognised purpose rather than defaulting
it — an unclassified purpose defaulted to excluded is a disclosure the patient
will never be told about.

The six-year lookback is enforced, and the accounting **states its own scope**:
a list headed only "disclosures" invites the reader to conclude it is every time
their record was touched, and it is deliberately not that.

## The resources are validated against a real FHIR schema

The gap list said the resources were "hand-built against R4 and not certified
conformant". The Java validator is still absent, so certification is still
blocked — but that phrasing was covering something more basic: **the resources
had never been checked against any FHIR schema at all.**

`validate_conformance.py` checks every resource the mapper emits against the
`fhir.resources` **R4B** models:

| | |
|---|---|
| resources validated | **28** |
| by type | `Encounter`=10, `Observation`=5, `Patient`=13 |
| failures | **0** |

### Mind the version — this one is a trap

`fhir.resources` defaults to **R5**, where `Encounter.class` became a list and
`period` became `actualPeriod`. Validating R4 resources against the R5 models
fails **every Encounter**, and reading those as bugs would be wrong. A test
pins this, so the audit can never be "fixed" by mangling the resources to
satisfy the wrong version.

### It found a real bug

`map_patient` built the `HumanName` unconditionally, so a sparse PID produced:

```json
"name": [{"use": "official", "family": "", "given": []}]
```

Not conformant R4 on two counts: `string` requires at least one non-blank
character, and an empty repeating element must be **absent**, not `[]`.

It is also wrong in a way that matters downstream. An empty `HumanName` asserts
*"this patient has a name, and it is blank"* — a receiver has to decide what to
render, and some will happily display a blank. **Absence** says *"the source
told us nothing"*, which is the true statement.

`Patient.name` is now omitted when PID-5 carries nothing, with a warning that
says why. **The existing 106 tests did not catch this and structurally could
not** — `test_interop.py` snapshots the mapper's own output, so a wrong shape
is recorded as the expected one.

## The v2 parser is cross-checked against `python-hl7`

12 messages, agreeing on PID-3.1 and PID-5.1, **0 disagreements**. Two
differences surfaced that are *not* disagreements, and both are worth naming:

- **Escapes are a layering choice.** `python-hl7` returns the raw field and
  unescapes on demand; this parser unescapes at parse time, because every
  caller here wants the decoded value. `SMITH \T\ JONES` is `SMITH & JONES`
  once the subcomponent-separator escape is decoded. The audit applies
  `unescape` to the reference first, otherwise it measures the layer rather
  than the parse.
- **Absent fields.** `python-hl7` raises `IndexError` for a PID field that is
  not present; this parser returns an empty string. Neither is wrong, but that
  difference is exactly the kind that becomes a 500 on a real feed, so it is
  recorded rather than smoothed over.

## The official HL7 validator runs, and every resource passes

The gap list said this was blocked because *"the HL7 validator is a Java
application"*. It is — and Java is a free download that was never attempted.
See [`TOOLCHAIN.md`](TOOLCHAIN.md).

```bash
python run_hl7_validator.py
```

| | |
|---|---|
| resources validated | **28** |
| clean | **28** |
| errors | **0** |
| warnings | **5** (down from 34 — see narrative, below) |

It got there from **24 errors**, in three classes — every one of which the R4B
schema check passed, because the JSON was structurally perfect in all of them.

### 1. `urn:oid:MAIN_HOSP` — 12 of 28 resources

HL7 v2 assigning authorities are usually local mnemonics (`MAIN_HOSP`,
`WEST_CAMPUS`), and the mapper wrapped every one in `urn:oid:` regardless.

This matters well past conformance. **An identifier system is what makes two
MRNs comparable or not.** A malformed one silently makes every identifier from
that facility incomparable with anything else — including itself under a
different spelling. `_assigning_authority_system` now emits `urn:oid:` only for
something that actually is an OID.

One existing test asserted `ident["system"] == "urn:oid:MAIN_HOSP"` — it was
**pinning the bug**, and has been corrected.

### 2. `http://example.org/…` extension canonicals — 9 of 28

example.org is reserved for documentation. An extension canonical is an
**identity**, so one published under a reserved domain can never be resolved by
anybody, and the validator rejects it outright.

### 3. `coding.display` = "GLUCOSE" for LOINC `2345-7`

LOINC's display for that code is *"Glucose [Mass/volume] in Serum or Plasma"*.
The mapper copied the v2 OBX-3.2 label into a field that belongs to the **code
system**, asserting something LOINC does not say.

**This is terminology validation, and no amount of schema checking reaches
it.** The v2 label is not lost — it moved to `code.text`, which is exactly the
field for *what the source actually said*.

### The extensions are now properly defined

Moving off example.org surfaced a different error: the extension *"could not be
found"* — correct, because nothing resolved the canonical. `conformance/` now
carries real `StructureDefinition` resources for both, passed with `-ig`:

- `urn:healthcare-hm:fhir:extension:v2-z-segment` — site-defined Z-segment
  content, which by definition has no standard mapping
- `urn:healthcare-hm:fhir:extension:v2-pid8-original` — the original PID-8
  code, preserving the difference between *"we do not know"* and *"the sender
  told us something FHIR cannot express"*

Nine of the fourteen new tests need no Java at all and always run.

## The matching parameters are estimated from the data

`Matcher` took `m` as a hard-coded constant per field — a number that describes
how dirty *somebody else's* feed is. The standard answer with no labelled pairs
is EM on the unlabelled comparison vectors, and the gap list named it as
missing.

```bash
python run_em.py
```

### 1. Does EM recover planted parameters with no labels?

Parameters planted, comparison vectors generated from them, labels thrown away:

| field | m true | m est | u true | u est |
|---|---|---|---|---|
| `last_name` | 0.9200 | 0.9209 | 0.0200 | 0.0172 |
| `first_name` | 0.8800 | 0.8674 | 0.0500 | 0.0521 |
| `birth_date` | 0.9500 | 0.9624 | 0.0010 | 0.0007 |
| `sex` | 0.9800 | 0.9807 | 0.5000 | 0.5049 |
| `postal_code` | 0.8500 | 0.8692 | 0.0300 | 0.0312 |

Match prior 0.150 true against 0.147 estimated. Worst error across all ten
parameters: **0.019**.

### 2. Does it match any better? — and the trap that nearly hid the answer

Recovering a parameter beautifully and then linking the same records is a result
about EM, not about the MPI. So: a population with a **known** duplicate
structure and realistic corruption, EM seeing only the comparison vectors.

| | default | EM + **old** thresholds | EM + **FS** thresholds |
|---|---|---|---|
| precision | 1.0000 | 1.0000 | 1.0000 |
| recall | 0.8553 | 0.8994 | **0.9308** |

A Fellegi-Sunter threshold is a number of **bits of log-likelihood ratio**, and
that ratio is computed from `m` and `u`. Re-estimating the parameters moves
every score, so a cut-off calibrated for the old parameters lands somewhere
else on the new curve. **Thresholds belong to the parameters.**

`em.thresholds_for()` does what the framework actually prescribes — choose both
cut-offs to *bound the two error rates*, using the fitted model for the
probabilities. That gives the best recall of the three arms. The asymmetry
stays deliberate: a false link is a patient-safety event and a false non-link
fragments a chart, so the two rates are separate arguments rather than one
number.

### A correction worth reading

An earlier version of this table came from a fixture with **fourteen
surnames**, and showed the middle column *losing* 20 points of recall — which
was written up as "keeping the old thresholds is worse". Making the name pool
realistic (for the blocking work below) changed the population, and on the new
one the old thresholds land slightly **better** than the defaults instead.

The direction was never the property. **That re-estimating the parameters moves
every score is the property; which way it moves is a fact about the data.** The
test now asserts that it moves, not which way — and separately that the
FS-derived thresholds beat both alternatives, which held on both fixtures.

This is the second time in this portfolio a number measured on one fixture got
written up as a property of a method. It is a cheap mistake to make and an easy
one to catch, provided the tests assert the mechanism rather than the
measurement.

### Three ways this goes wrong, all handled

**Label switching.** Nothing in the likelihood says which latent class is
"match" — swapping the classes *and* their parameters gives an identical fit.
Roughly half of all runs would return `m` and `u` inverted, and the matcher
would then score agreement as evidence **against** a match. A test starts EM
deliberately backwards and requires it to land the right way round.

**Missing is not disagreement.** A blank field drops out of that pair's
likelihood and that field's update. Counting it as disagreement punishes
incomplete records — exactly the ones an MPI most needs to match.

**Degenerate solutions.** A field that always agrees drives `m` to 1 and
`log(m/u)` to infinity, so one field silently becomes the whole score.
`sanity()` reports anything pinned at the clamp — and on the real population it
**does** fire, on `sex` and `postal_code`.

*(That check had to be corrected once: the first version flagged any `u` below
`10 × EPS` and cried wolf on `birth_date`, whose true `u` really is ~0.001.
Agreement on a full date of birth between two random people* is *that rare —
which is the whole reason the field carries weight. A check that fires on a
correct fit trains people to ignore it.)*

## Blocking recall, and refusing to build a super-patient

Two gaps that turn out to be the same gap from opposite ends. **Blocking**
decides which pairs are ever *compared*; **transitive closure** decides which
comparisons are allowed to *combine*. One bounds recall from below, the other
threatens precision from above, and no amount of scoring fixes either.

### Blocking recall is a ceiling nothing downstream can lift

The single default key is *(surname initial, birth year)*. A typo in either
field puts two records in different blocks and they are never compared.

The fix is not a cleverer single key — every key depends on a field, and that
field can be wrong. It is **several independent keys**, chosen so a corruption
that defeats one does not defeat the others:

| pass | survives |
|---|---|
| surname initial + birth year | *the original — defeated by a surname typo or wrong year* |
| soundex(surname) + sex | most surname typos |
| exact birth date | every name error |
| postcode + given initial | surname **and** date errors |

| | pairs proposed | blocking recall |
|---|---|---|
| single pass | 481 | 0.9308 |
| **four passes** | 3,282 | **1.0000** |

A pair is a candidate if **any** pass proposes it, so recall is monotone in the
number of passes and the cost is compute rather than correctness. Oversized
blocks are dropped and **reported** — block size is quadratic in pair count, so
one 10,000-record block proposes fifty million pairs while adding almost no
recall, and a block that large means the key has stopped discriminating.

*(Getting this demo honest needed a fix to the fixture: a first version used
fourteen surnames, soundex collapsed the population into 41 blocks, and the
phonetic pass looked useless when it was the test data that was unrealistic.
Names are Zipf-distributed, so the pool now has a heavy head and a long tail.)*

### The super-patient

If A links to B and B links to C, is A the same person as C?

Taking the closure blindly is how an MPI swallows a whole family into one
identity — each link looked reasonable, the chain did not, and the merged
record then matches even more things. Refusing to close is also wrong: it
leaves one person as three records, which is the problem an MPI exists to
solve.

`safe_components` refuses a component showing the signatures of a chain that
has gone wrong:

- **too large** for the population's duplicate rate
- **internally contradictory** — two records in the same component actively
  disagreeing on birth date or sex means the chain passed through a bad link
- **weakest link** — held together by one barely-above-threshold edge

A missing value is **not** a contradiction; treating absence as disagreement
would split exactly the sparse records an MPI most needs to join. And a refused
component is not discarded — it goes to review **as a unit**, which is the
honest output: *"these five records are probably not all one person, and a
human needs to say where the chain breaks."*

## Narrative: the human-readable half

`dom-6` is easy to dismiss as a formatting rule. It is not. The narrative is
the part a clinician can actually **read** when the structured data is
unfamiliar, partially mapped, or carries extensions the receiver does not
understand — and in a v2-to-FHIR bridge that is the normal case, not the edge
case. A receiver that cannot interpret a Z-segment extension can still read the
row that says what was in it.

| | validator warnings |
|---|---|
| before | 34 |
| **after** | **5** |

The five left are all *"observations should have a performer"*. OBX-16 carries
the responsible observer and this feed does not send it, so emitting one would
be inventing data.

### The rule that matters: narrative must not say more than the data

`generated` status asserts the text was **derived** from the resource and adds
nothing. Honouring that means a missing field produces **no row** — not the
word "unknown", which would be adding content. A resource with nothing to say
gets `empty` status rather than an empty `generated` div, because those are
different claims.

`narrative.check()` verifies the div still contains every value the structured
data carries, which catches the realistic failure: somebody hand-edits a div,
or a template drifts from the fields it claims to render.

### Escaping is a security boundary, not a formatting detail

The narrative is XHTML and gets **rendered**. A name of
`<script>alert(1)</script>` — or far more likely one containing a literal `&`
from a v2 feed — must not break out of its cell. There is a test with a hostile
name, and another asserting no bare angle bracket survives into any text node.

*(The check needed fixing once: a first version stripped the literal `<div` and
missed `<div xmlns="...">`, so it reported an unescaped `>` on every single
resource. That is the second cry-wolf check written in this session — the other
was `em.sanity` — so it now has a test of its own.)*

### And it surfaced a real modelling error

The validator also flagged `Observation.value…coding[0]` for having **no
system**. That was mine: this feed sends `NEG^No growth` with no OBX-5.3, and
the mapper emitted `coding: [{"code": "NEG"}]` — asserting NEG is a code
without saying whose. *NEG means different things in different labs'
dictionaries.*

A coding is now emitted only when the source names a system; otherwise the
value is **text only**, which says exactly what happened and loses nothing,
because there was never a resolvable code to lose. Unknown v2 mnemonics become
a namespaced URN rather than being passed through raw — a bare `L` is not a URI,
and emitting it as one is the same class of error as `urn:oid:MAIN_HOSP`.

## An accounting is a process, not a list

`disclosures.accounting()` produces the list an individual is entitled to. The
right in **45 CFR 164.528** is not a list — it is a process with deadlines,
limits and exceptions, and an entity that can produce a perfect list and cannot
show it responded in time has still failed.

**The 60-day clock.** A request carries its due date from the moment it is
logged, because a deadline that has to be derived on demand is a deadline
nobody is watching. One extension of 30 days is permitted; a second is refused,
and so is a *silent* one — the regulation requires written notice with a reason,
so an extension with no reason recorded is not an extension.

**The first one is free.** One accounting per twelve months at no charge.
Charging for the first is a straightforward violation, and it is easy to get
backwards because *"charge unless told otherwise"* is the natural
implementation and is exactly wrong. `respond()` refuses an unlawful fee rather
than warning about it.

**The research summary exception**, 164.528(b)(4): 50 or more research
disclosures may be given as a summary of protocols rather than itemised.

> **The threshold is per protocol, not per request** — the detail most easily
> got wrong. Two protocols of 30 records each do **not** qualify, and treating
> them as 60 would replace an itemisation the individual is entitled to with a
> summary they are not obliged to accept.

**Business associates.** Disclosures made by a BA on the entity's behalf are
the *entity's* to account for, so an accounting covering only what this system
did is incomplete by construction — and incomplete in a direction nobody
notices, because the list still looks like a list. Overdue BAs surface as
`completeness_caveats`, kept separate from `excludes`: an exclusion is
something deliberately left out, a BA gap is something that may be missing
without anyone knowing.

### Building it found a field doing two jobs

The summary exception first grouped on `basis` — and `basis` is auto-filled
from the purpose classification when the caller supplies none. So sixty research
disclosures with **no protocol recorded** all shared the string *"research is
accountable…"* and were summarised together under it.

That is the exception firing where it does not apply. A `protocol` column now
exists, and unlike `basis` it is **never auto-filled**: a research disclosure
with no protocol genuinely has none, stays itemised, and is not folded into an
"other" bucket.

## What is still missing, and why it cannot be closed here

- **No OAuth2 authorisation server.** No `/authorize` redirect, no PKCE, no
  client registration, no refresh tokens, no `aud` validation, no JWKS, no
  asymmetric signing — these tokens are HMAC-signed with a local secret, which
  authenticates nothing about the *client*. A real deployment uses an IdP; the
  reason to write the token layer was to put the scope semantics somewhere they
  can be tested.
- **No profiles are asserted.** The official HL7 validator now runs and every
  resource passes with **zero errors** (see above) — but that is *base R4*
  conformance. No US Core, no `meta.profile`, no terminology server, and
  nothing checks the mapping's clinical fidelity. A resource can be perfectly
  conformant and still be clinically wrong.
- **No `Observation.performer`.** The five remaining validator warnings are
  all "observations should have a performer". OBX-16 carries the responsible
  observer and this feed does not send it — emitting one would be inventing
  data. Closing it needs a feed that populates OBX-16.
- **The narrative is a table, not prose.** It is accurate and machine-derived,
  which is what `generated` promises, and it is not what a clinician would
  write. Real systems use a per-profile template.
- **The EM model assumes conditional independence, which is false.** First
  name and sex are correlated; postal code and surname are correlated through
  families and neighbourhoods. The usual consequence is over-confident scores.
  Real deployments use latent class models with interaction terms or Winkler's
  conditional-dependence variants; this is the standard baseline. There is also
  still no active-learning loop from clerical decisions.
- **The blocking passes use Soundex, not a good phonetic encoder.** Soundex is
  tuned for English surnames, treats the first letter as sacred (so a
  first-character typo defeats it), and collapses genuinely different names.
  Double Metaphone or a learned encoder is what a real system uses. There is
  also no name-standardisation dictionary — nicknames, transliteration
  variants and compound surnames are all unhandled.
- **The closure guards are heuristics, not a model.** `max_size`, the strong
  fields and the weakest-link threshold are policy numbers, not learned ones. A
  real system tunes them against clerical outcomes, and there is still no
  active-learning loop feeding those decisions back.
- **The API is read-only.** No `_history`, no `vread`, no conditional read, no
  `If-Match`/ETag concurrency, no writes, no chained search, no `_has`, no
  `$everything`, no `_sort`, no `_summary`, no TLS. Paging is by offset, which
  is unstable under concurrent writes; a real server uses a cursor.
- **No ORM / SIU / DFT / MDM**, no OBX sub-ID grouping, no MSH-18 character-set
  negotiation.
- **No patient-facing rendering of the accounting, and no identity proofing.**
  The workflow produces the response object (see above); turning it into
  something a patient receives — a document, a portal view, delivery, a fee
  schedule, an appeal path — is not built. Nor is verifying that the requester
  is who they say they are, which is the step that actually protects the
  record.
- **In-memory SQLite, single-threaded ingestion.** No persistence, no
  backpressure, no connection pooling.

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
| `src/smart.py` | SMART tokens: issuance, expiry, revocation, scope semantics |
| `serve.py` | FHIR R4 REST API: search, paging, `_include`, OperationOutcome |
| `demo_api.py` | exercises the API, refusals first |
| `src/mpi.py` | Fellegi-Sunter matching, frequency-based weights, clerical review |
| `src/disclosures.py` | accounting of disclosures under 45 CFR 164.528 |
| `validate_conformance.py` | R4B validation + python-hl7 cross-check; found the empty-name bug |
| `run_hl7_validator.py` | official HL7 validator; found all three error classes |
| `conformance/` | StructureDefinitions for the two v2 extensions |
| `src/em.py` | EM for m/u, plus thresholds derived from the fit |
| `run_em.py` | plant-and-recover, then does it actually match better |
| `src/blocking.py` | four blocking passes, and closure that refuses super-patients |
| `src/narrative.py` | generated narrative, with escaping and a drift check |
| `src/disclosure_requests.py` | the 60-day clock, the fee rule, the summary exception |
| `tests/test_disclosure_requests.py` | 19 tests, no Java needed |
| `tests/test_narrative.py` | 13 tests incl. a hostile name |
| `tests/test_blocking.py` | 17 tests, no reference library needed |
| `tests/test_em.py` | 16 tests, no reference library needed |
| `tests/test_hl7_validator.py` | 14 tests; 13 need no Java |
| `tests/test_conformance.py` | 6 tests, incl. one pinning the R4-vs-R5 trap |
| `tests/test_mpi.py` | 25 tests: rare-name weighting, the grey band, blocking recall |
| `tests/test_api.py` | 31 tests: tokens, the patient-scope breach case, paging, audit |
| `tests/test_interop.py` | 50 tests |
