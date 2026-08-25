# Official HL7 FHIR validator report

The gap list said this was blocked because "the HL7 validator is a Java
application". It is -- and Java is a free download that was never attempted.
See [`TOOLCHAIN.md`](TOOLCHAIN.md).

## Result

| | |
|---|---|
| resources validated | **28** |
| clean | **28** |
| with errors | **0** |
| total errors | **0** |
| warnings | 5 |

Narrative is now generated for every resource (`src/narrative.py`), which took
the warning count from **34 to 5**. The remaining five are all *"observations
should have a performer"* -- OBX-16 carries the responsible observer and this
feed does not send it, so emitting one would be inventing data.

## What this catches that the schema check does not

`validate_conformance.py` checks the resources against the `fhir.resources`
R4B models -- a SCHEMA check: *is the JSON shaped like a Patient?* Everything
below was structurally perfect and still wrong.

### 1. `urn:oid:MAIN_HOSP` -- 12 of 28 resources

HL7 v2 assigning authorities are usually local mnemonics (`MAIN_HOSP`,
`WEST_CAMPUS`), and the mapper wrapped every one in `urn:oid:` regardless.
`urn:oid:MAIN_HOSP` is not a valid OID URN.

This matters well beyond conformance. **An identifier system is what makes two
MRNs comparable or not.** A malformed one silently makes every identifier from
that facility incomparable with anything else -- including itself, under a
different spelling. `_assigning_authority_system` now emits `urn:oid:` only for
something that actually is an OID, and a namespaced URN otherwise.

### 2. `http://example.org/...` extension canonicals -- 9 of 28

example.org is reserved for documentation. An extension canonical is an
**identity**, so one published under a reserved domain can never be resolved by
anybody. The validator rejects it outright.

### 3. `coding.display` = "GLUCOSE" for LOINC `2345-7`

LOINC's display for that code is *"Glucose [Mass/volume] in Serum or Plasma"*.
The mapper copied the v2 OBX-3.2 label into a field that belongs to the code
system, asserting something LOINC does not say.

**This is terminology validation, and no amount of schema checking reaches
it.** The v2 label is not lost -- it now lives in `code.text`, which is exactly
the field for *what the source actually said*.

## The extensions are now properly defined

Moving off example.org surfaced a different error: the extension *"could not be
found"*. That is correct -- nothing resolved the canonical.

`conformance/` now carries real `StructureDefinition` resources for both
extensions, passed to the validator with `-ig`:

- `urn:healthcare-hm:fhir:extension:v2-z-segment` -- site-defined Z-segment
  content, which by definition has no standard mapping
- `urn:healthcare-hm:fhir:extension:v2-pid8-original` -- the original PID-8
  code, preserving the difference between *"we do not know"* and *"the sender
  told us something FHIR cannot express"*

## What this still does not do

No US Core or other profiles are asserted, so this is base-R4 conformance only.
A resource can be perfectly conformant and still be clinically wrong, and
nothing here checks the mapping's clinical fidelity.
