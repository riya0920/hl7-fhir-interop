"""Validate the mapper's FHIR output and the v2 parser against real libraries.

WHY THIS EXISTS
---------------
The gap list said: "No official FHIR validator report. The HL7 validator is a
Java application and is not installed. Resources are hand-built against R4 and
are **not certified conformant**."

The Java validator is still not installed -- there is no JRE on this machine,
so that part stands. But "not certified conformant" was doing a lot of work: it
covered the fact that the resources had never been checked against *any* FHIR
schema at all. `fhir.resources` provides R4B models, and that is enough to
answer the much more basic question the gap list was quietly avoiding: **is
this even structurally valid FHIR?**

It was not, in one case. See below.

Likewise the v2 parser is cross-checked against `python-hl7`.

MIND THE VERSION -- THIS IS A TRAP
-----------------------------------
`fhir.resources` defaults to **R5**, and `Encounter` changed shape between R4
and R5: `class` became a list, and `period` became `actualPeriod`. Validating
R4 resources against the R5 models reports a failure for every Encounter, and
reading those as bugs would be wrong. This module validates against **R4B**
explicitly, which is what the project targets.

WHAT THIS STILL DOES NOT DO
----------------------------
R4B schema validity is a floor, not conformance. There are no profiles, no
`meta.profile`, no terminology-server checks, no invariants beyond what the
models encode. A resource can be structurally perfect and still say something
clinically wrong.

Run:  python validate_conformance.py
"""

from __future__ import annotations

import os
import sys
import warnings

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import feed
import hl7v2
import mapper

try:
    from fhir.resources.R4B.encounter import Encounter
    from fhir.resources.R4B.observation import Observation
    from fhir.resources.R4B.patient import Patient
    import hl7 as hl7py
except ImportError as exc:                              # pragma: no cover
    print("fhir.resources / python-hl7 not installed (%s)." % exc)
    print("This is an OPTIONAL audit; src/ does not depend on them.")
    raise SystemExit(0)

MODELS = {"Patient": Patient, "Encounter": Encounter,
          "Observation": Observation}


def validate_fhir():
    """Every resource the mapper emits, against the R4B models."""
    ok, failures, by_type = 0, [], {}
    for name in feed.GOLDEN:
        try:
            msg = hl7v2.parse(feed.GOLDEN[name])
        except hl7v2.ParseError:
            continue                       # deliberately malformed fixtures
        for res in mapper.map_message(msg).resources:
            rtype = res.get("resourceType")
            model = MODELS.get(rtype)
            if model is None:
                continue
            by_type[rtype] = by_type.get(rtype, 0) + 1
            try:
                model.model_validate(res)
                ok += 1
            except Exception as exc:
                failures.append((name, rtype, str(exc).splitlines()[1].strip()
                                 if len(str(exc).splitlines()) > 1
                                 else str(exc)[:120]))
    return {"valid": ok, "failures": failures, "by_type": by_type}


def crosscheck_v2():
    """PID fields, mine against python-hl7.

    ESCAPES ARE A LAYERING DIFFERENCE, NOT A DISAGREEMENT. `python-hl7` is a
    low-level parser that returns the raw field and unescapes on demand; this
    parser unescapes at parse time, because every caller here wants the decoded
    value. Both are defensible. The comparison applies `unescape` to the
    reference before comparing, otherwise it measures the layer rather than the
    parse.
    """
    agree, differ, notes = 0, [], []
    for name in feed.GOLDEN:
        raw = feed.GOLDEN[name]
        try:
            mine = hl7v2.parse(raw)
        except hl7v2.ParseError as exc:
            notes.append((name, "this parser refused: %s" % exc))
            continue
        try:
            ref = hl7py.parse(raw)
        except Exception as exc:                        # pragma: no cover
            notes.append((name, "python-hl7 refused: %s" % type(exc).__name__))
            continue

        pid = mine.first("PID")
        if pid is None:
            continue
        try:
            ref_mrn = ref.unescape(str(ref.segment("PID")[3][0][0]))
            ref_fam = ref.unescape(str(ref.segment("PID")[5][0][0]))
        except IndexError:
            # python-hl7 raises on an absent field; this parser returns "".
            notes.append((name, "python-hl7 raised IndexError on an absent "
                                "PID field; this parser returns an empty "
                                "string instead of raising"))
            continue

        got = (pid.component(3, 1), pid.component(5, 1))
        want = (ref_mrn, ref_fam)
        if got == want:
            agree += 1
        else:
            differ.append((name, got, want))
    return {"agree": agree, "differ": differ, "notes": notes}


def main():
    fhir = validate_fhir()
    v2 = crosscheck_v2()

    print("=" * 72)
    print("  FHIR R4B validation of every mapped resource")
    print("     resources validated : %d" % fhir["valid"])
    print("     by type             : %s"
          % ", ".join("%s=%d" % kv for kv in sorted(fhir["by_type"].items())))
    print("     failures            : %d" % len(fhir["failures"]))
    for name, rtype, err in fhir["failures"]:
        print("        %-20s %-12s %s" % (name, rtype, err))
    print()
    print("  HL7 v2 parser cross-checked against python-hl7")
    print("     messages agreeing   : %d" % v2["agree"])
    print("     disagreements       : %d" % len(v2["differ"]))
    for name, got, want in v2["differ"]:
        print("        %-20s mine=%s ref=%s" % (name, got, want))
    for name, note in v2["notes"]:
        print("     note %-18s %s" % (name, note))
    print("=" * 72)

    doc = os.path.join(ROOT, "docs")
    os.makedirs(doc, exist_ok=True)
    path = os.path.join(doc, "CONFORMANCE_AUDIT.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("""# Conformance audit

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
| resources validated | **%d** |
| by type | %s |
| failures | **%d** |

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
| messages agreeing on PID-3.1 and PID-5.1 | **%d** |
| disagreements | **%d** |

Two differences are worth naming because they are **not** disagreements:

**Escapes are a layering choice.** `python-hl7` returns the raw field and
unescapes on demand; this parser unescapes at parse time, because every caller
here wants the decoded value. `SMITH \\T\\ JONES` is `SMITH & JONES` once
`\\T\\` -- the escape for the subcomponent separator -- is decoded. The audit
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
""" % (fhir["valid"],
       ", ".join("%s=%d" % kv for kv in sorted(fhir["by_type"].items())),
       len(fhir["failures"]), v2["agree"], len(v2["differ"])))
    print("wrote", path)


if __name__ == "__main__":
    main()
