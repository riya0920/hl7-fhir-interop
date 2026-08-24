# Conformance audit

The gap list said the resources were "hand-built against R4 and **not certified
conformant**". The Java validator is still absent -- there is no JRE here -- so
certification stands as blocked. But that phrasing was covering something more
basic: the resources had never been checked against **any** FHIR schema.

`fhir.resources` provides R4B models, which answers the question the gap list
was avoiding: *is this even structurally valid FHIR?*

## Mind the version -- this is a trap

`fhir.resources` defaults to **R5**, and `Encounter` changed shape between R4
and R5: `class` became a list and `period` became `actualPeriod`. Validating R4
resources against R5 models reports a failure for **every Encounter**, and
reading those as bugs would be wrong. This audit validates against **R4B**,
which is what the project targets.

## Result

| | |
|---|---|
| resources validated | **28** |
| by type | Encounter=10, Observation=5, Patient=13 |
| failures | **0** |

## It found a real bug

`map_patient` built the `HumanName` unconditionally, so a sparse PID produced:

```json
"name": [{"use": "official", "family": "", "given": []}]
```

That is not conformant R4 on two counts. The `string` type requires at least
one non-blank character, so `family: ""` is invalid; and an empty repeating
element must be **absent**, not `[]`.

It is also wrong in a way that matters downstream. An empty `HumanName` asserts
*"this patient has a name, and it is blank"* -- a receiver has to decide what to
render for that, and some will happily display a blank. **Absence** says *"the
source told us nothing"*, which is the true statement.

`Patient.name` is now omitted when PID-5 carries nothing, and a warning records
why. The existing snapshot tests did not catch this, and structurally could
not: they snapshot this mapper's own output, so a wrong shape is simply
recorded as the expected one.

## HL7 v2 parser vs `python-hl7`

| | |
|---|---|
| messages agreeing on PID-3.1 and PID-5.1 | **12** |
| disagreements | **0** |

Two differences are worth naming because they are **not** disagreements:

**Escapes are a layering choice.** `python-hl7` returns the raw field and
unescapes on demand; this parser unescapes at parse time, because every caller
here wants the decoded value. `SMITH \T\ JONES` is `SMITH & JONES` once
`\T\` -- the escape for the subcomponent separator -- is decoded. The audit
applies `unescape` to the reference before comparing, otherwise it would be
measuring the layer rather than the parse.

**Absent fields.** `python-hl7` raises `IndexError` for a PID field that is not
present; this parser returns an empty string. Neither is wrong, but the
difference is exactly the kind that turns into a 500 on a real feed, so it is
recorded rather than smoothed over.

## What this still does not do

R4B schema validity is a **floor, not conformance**. No profiles, no
`meta.profile`, no terminology-server checks, no invariants beyond what the
models encode. A resource can be structurally perfect and still say something
clinically wrong.
