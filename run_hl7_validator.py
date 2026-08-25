"""Validate the mapper's output with the OFFICIAL HL7 FHIR validator.

WHY THIS IS DIFFERENT FROM THE R4B SCHEMA CHECK
------------------------------------------------
`validate_conformance.py` checks the resources against the `fhir.resources`
R4B models. That is a SCHEMA check: is the JSON shaped like a Patient?

The HL7 validator is the reference implementation, and it checks things a
schema cannot:

  * whether an identifier `system` is a well-formed URI for what it claims
  * whether an extension's canonical URL is legal and RESOLVABLE
  * whether a `coding.display` matches what the CODE SYSTEM actually says

The gap list said this was blocked because "the HL7 validator is a Java
application". It is -- and Java is a free download that was never attempted.
See TOOLCHAIN.md.

WHAT IT FOUND, THAT THE SCHEMA CHECK DID NOT
---------------------------------------------
24 errors across 28 resources, in three classes. All three were invisible to
R4B model validation because the JSON was structurally perfect in every case.

1. `urn:oid:MAIN_HOSP` -- 12 of 28. HL7 v2 assigning authorities are usually
   local mnemonics, and the mapper wrapped every one of them in `urn:oid:`
   regardless. An identifier system is what makes two MRNs comparable or not;
   a malformed one silently makes every identifier from that facility
   incomparable with anything, including itself under another spelling.

2. `http://example.org/...` extension canonicals -- 9 of 28. example.org is
   reserved for documentation, so an extension published under it can never be
   resolved by anyone. The validator rejects it outright.

3. `coding.display` = "GLUCOSE" for LOINC 2345-7 -- whose display is "Glucose
   [Mass/volume] in Serum or Plasma". The mapper was copying the v2 OBX-3
   label into a field that belongs to the code system, which asserts something
   LOINC does not say. This is TERMINOLOGY validation, and no amount of schema
   checking reaches it.

All three are fixed. The v2 label is not lost -- it lives in `code.text`, which
is the field for "what the source actually said".

AND THE EXTENSIONS ARE NOW DEFINED
-----------------------------------
Moving off example.org left a different error: the extension "could not be
found". That is correct -- a canonical URL is an identity, and nothing resolved
it. `conformance/` now carries real StructureDefinitions for both extensions,
passed to the validator with `-ig`. With those, all 28 resources validate with
ZERO errors.

Run:  python run_hl7_validator.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import warnings

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import toolchain

import feed
import hl7v2
import mapper
import narrative

CONFORMANCE = os.path.join(ROOT, "conformance")
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def write_resources(target, with_narrative=True):
    """Every resource the mapper produces, one file each.

    Narrative is added HERE rather than inside `mapper`, so the snapshot tests
    keep asserting the mapper's structured output on its own. The `dom-6`
    warnings the validator raises are about the resource as PUBLISHED, and this
    is the publishing step.
    """
    os.makedirs(target, exist_ok=True)
    n = 0
    for name in feed.GOLDEN:
        try:
            msg = hl7v2.parse(feed.GOLDEN[name])
        except hl7v2.ParseError:
            continue                       # deliberately malformed fixtures
        resources = mapper.map_message(msg).resources
        if with_narrative:
            resources = narrative.add_to_all(resources)
        for i, res in enumerate(resources):
            path = os.path.join(
                target, "%s_%d_%s.json" % (name, i, res["resourceType"]))
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=1)
            n += 1
    return n


def validate(target, use_ig=True, timeout=900):
    """Run the validator. Returns (parsed summary, raw output)."""
    java = toolchain.java_exe()
    jar = toolchain.jar("validator_cli.jar")
    if not (java and jar):
        return None, (toolchain.why_not() or "validator_cli.jar absent")

    cmd = [java, "-jar", jar, target, "-version", "4.0.1"]
    if use_ig and os.path.isdir(CONFORMANCE):
        cmd += ["-ig", CONFORMANCE]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    raw = ANSI.sub("", (proc.stdout or "") + (proc.stderr or ""))

    errors, warns, files_ok, files_bad = [], [], 0, 0
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("Success:"):
            files_ok += 1
        elif line.startswith("*FAILURE*"):
            files_bad += 1
        elif line.startswith("Error @"):
            errors.append(re.sub(r", validating against.*", "", line))
        elif line.startswith("Warning @"):
            warns.append(re.sub(r", validating against.*", "", line))

    return {"files_ok": files_ok, "files_failed": files_bad,
            "errors": errors, "warnings": warns}, raw


def main():
    if not toolchain.java_exe():
        print("No JDK found. This is an OPTIONAL audit -- src/ does not need "
              "Java.\n%s" % toolchain.why_not())
        return 0
    if not toolchain.jar("validator_cli.jar"):
        print("validator_cli.jar not present; see TOOLCHAIN.md")
        return 0

    target = tempfile.mkdtemp(prefix="se1-fhir-")
    n = write_resources(target)
    print("validating %d resources with the official HL7 validator ..." % n)
    print("(first run downloads the FHIR definition packages; allow minutes)")

    summary, raw = validate(target)
    if summary is None:
        print(raw)
        return 0

    print("=" * 72)
    print("  resources validated : %d" % n)
    print("  clean               : %d" % summary["files_ok"])
    print("  with errors         : %d" % summary["files_failed"])
    print("  total errors        : %d" % len(summary["errors"]))
    print("  total warnings      : %d" % len(summary["warnings"]))
    print("=" * 72)
    for line in summary["errors"][:10]:
        print("   ", line[:150])

    doc = os.path.join(ROOT, "docs")
    os.makedirs(doc, exist_ok=True)
    path = os.path.join(doc, "HL7_VALIDATOR_REPORT.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("""# Official HL7 FHIR validator report

The gap list said this was blocked because "the HL7 validator is a Java
application". It is -- and Java is a free download that was never attempted.
See [`TOOLCHAIN.md`](TOOLCHAIN.md).

## Result

| | |
|---|---|
| resources validated | **%d** |
| clean | **%d** |
| with errors | **%d** |
| total errors | **%d** |
| warnings | %d |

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
""" % (n, summary["files_ok"], summary["files_failed"],
       len(summary["errors"]), len(summary["warnings"])))
    print("wrote", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
