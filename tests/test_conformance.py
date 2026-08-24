"""FHIR R4B schema validation and a v2 parser cross-check.

SKIPS when `fhir.resources` / `python-hl7` are absent. `src/` depends on
neither; they audit the implementation rather than provide it.

These fill a hole the existing suite structurally could not. `test_interop.py`
snapshots the mapper's output, so a wrong SHAPE is recorded as the expected
one -- which is exactly how `Patient.name` shipped as `[{"family": "",
"given": []}]` through 106 passing tests.
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import feed
import hl7v2
import mapper

pytest.importorskip("fhir.resources", reason="conformance audit only")
pytest.importorskip("hl7", reason="conformance audit only")

from fhir.resources.R4B.patient import Patient                # noqa: E402

import validate_conformance as V                              # noqa: E402


def test_every_mapped_resource_is_valid_r4b():
    """The question the gap list was avoiding: is this even valid FHIR?"""
    r = V.validate_fhir()
    assert r["failures"] == []
    assert r["valid"] >= 25
    assert set(r["by_type"]) == {"Patient", "Encounter", "Observation"}


def test_a_sparse_pid_omits_the_name_rather_than_emitting_an_empty_one():
    """REGRESSION TEST FOR THE BUG THIS AUDIT FOUND.

    An empty `HumanName` asserts "this patient has a name, and it is blank".
    Absence says "the source told us nothing", which is the true statement --
    and unlike the empty version, it is valid R4: `string` requires at least
    one non-blank character, and an empty repeating element must be absent.
    """
    result = mapper.map_message(hl7v2.parse(feed.GOLDEN["sparse_pid"]))
    patients = [r for r in result.resources if r["resourceType"] == "Patient"]
    assert patients
    for p in patients:
        assert "name" not in p
        Patient.model_validate(p)
    assert any("PID-5 carries no name" in w for w in result.warnings)


def test_a_populated_pid_still_produces_a_name():
    """The fix must not throw the baby out: a real name still maps."""
    result = mapper.map_message(hl7v2.parse(feed.GOLDEN["A01_clean"]))
    patients = [r for r in result.resources if r["resourceType"] == "Patient"]
    assert patients and patients[0]["name"][0]["family"]
    Patient.model_validate(patients[0])


def test_the_v2_parser_agrees_with_python_hl7():
    """Cross-checked after applying `unescape` to the reference -- otherwise
    the comparison measures a layering choice rather than the parse."""
    r = V.crosscheck_v2()
    assert r["differ"] == []
    assert r["agree"] >= 10


def test_escapes_are_decoded_at_parse_time():
    """`\\T\\` is the escape for the subcomponent separator, so the decoded
    value is `SMITH & JONES`. This parser decodes at parse time because every
    caller here wants the decoded value; python-hl7 leaves it to the caller.
    Both are defensible, and the difference is worth pinning.
    """
    import hl7 as hl7py

    raw = feed.GOLDEN["escaped_characters"]
    mine = hl7v2.parse(raw).first("PID").component(5, 1)
    ref = hl7py.parse(raw)
    assert mine == "SMITH & JONES"
    assert str(ref.segment("PID")[5][0][0]) != mine       # raw, still escaped
    assert ref.unescape(str(ref.segment("PID")[5][0][0])) == mine


def test_validating_against_r5_would_report_false_failures():
    """GUARDS THE TRAP.

    `fhir.resources` defaults to R5, where `Encounter.class` is a list and
    `period` is `actualPeriod`. Validating this project's R4 resources against
    R5 fails every Encounter, and someone who imported the default models would
    read those as bugs. This test documents that the failure is a version
    mismatch, so the audit is never "fixed" by mangling the resources.
    """
    from fhir.resources.encounter import Encounter as R5Encounter

    result = mapper.map_message(hl7v2.parse(feed.GOLDEN["A01_clean"]))
    encs = [r for r in result.resources if r["resourceType"] == "Encounter"]
    assert encs
    with pytest.raises(Exception):
        R5Encounter.model_validate(encs[0])
