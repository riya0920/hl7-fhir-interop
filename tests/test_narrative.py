"""Resource narrative -- the human-readable half, and the rules it must obey.

`dom-6` is easy to dismiss as a formatting rule. It is not: the narrative is
the part a clinician can read when the structured data is unfamiliar, partially
mapped, or carries extensions the receiver does not understand. In a
v2-to-FHIR bridge that is the normal case.

Nothing here needs Java or a reference library.
"""

import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import feed
import hl7v2
import mapper
import narrative as N


def _mapped(name="A01_clean"):
    return mapper.map_message(hl7v2.parse(feed.GOLDEN[name])).resources


# ------------------------------------------------------------------ basics
def test_a_narrative_is_added_with_generated_status():
    patient = [r for r in _mapped() if r["resourceType"] == "Patient"][0]
    out = N.build(patient)
    assert out["text"]["status"] == "generated"
    assert out["text"]["div"].startswith('<div xmlns="%s">' % N.XHTML_NS)


def test_the_original_resource_is_not_mutated():
    """A caller holding a reference should not find it changed underneath."""
    patient = [r for r in _mapped() if r["resourceType"] == "Patient"][0]
    before = "text" in patient
    N.build(patient)
    assert ("text" in patient) == before


def test_every_mapped_resource_gets_a_clean_narrative():
    for name in feed.GOLDEN:
        try:
            msg = hl7v2.parse(feed.GOLDEN[name])
        except hl7v2.ParseError:
            continue
        for res in mapper.map_message(msg).resources:
            assert N.check(N.build(res)) == []


# ------------------------------------- narrative must not say more than data
def test_a_missing_field_produces_no_sentence():
    """`generated` asserts the text was DERIVED from the resource and adds
    nothing. Emitting the word "unknown" for an absent field is adding
    content."""
    sparse = {"resourceType": "Patient", "gender": "female"}
    div = N.build(sparse)["text"]["div"]
    assert "female" in div
    assert "unknown" not in div.lower()
    assert "Date of birth" not in div


def test_a_resource_with_nothing_to_say_is_marked_empty():
    """`empty` means "there is no narrative". An empty `generated` div would
    claim a narrative was derived and came out blank, which is a different and
    false statement."""
    out = N.build({"resourceType": "Basic"})
    assert out["text"]["status"] == "empty"


def test_the_check_catches_a_narrative_that_drifted_from_the_data():
    """The realistic failure: somebody hand-edits a div, or a template drifts
    from the fields it claims to render."""
    patient = [r for r in _mapped() if r["resourceType"] == "Patient"][0]
    out = N.build(patient)
    out["text"]["div"] = '<div xmlns="%s"><p>nothing</p></div>' % N.XHTML_NS
    assert N.check(out) != []


# ------------------------------------------------------------- escaping
def test_a_hostile_name_cannot_break_out_of_its_cell():
    """The narrative is XHTML and gets RENDERED. This is a security boundary,
    not a formatting detail."""
    hostile = {"resourceType": "Patient",
               "name": [{"family": "<script>alert(1)</script>",
                         "given": ["A&B"]}]}
    div = N.build(hostile)["text"]["div"]
    assert "<script>" not in div
    assert "&lt;script&gt;" in div
    assert "&amp;B" in div


def test_ampersand_is_escaped_first():
    """If `&` were escaped last, `&lt;` would become `&amp;lt;`."""
    assert N.escape("<") == "&lt;"
    assert N.escape("&") == "&amp;"
    assert N.escape("&<") == "&amp;&lt;"


def test_no_bare_angle_bracket_survives_into_a_text_node():
    hostile = {"resourceType": "Patient",
               "name": [{"family": "a<b>c", "given": ["d&e"]}]}
    div = N.build(hostile)["text"]["div"]
    text_only = re.sub(r"<[^>]*>", "", div)
    assert "<" not in text_only and ">" not in text_only


def test_the_check_itself_does_not_cry_wolf():
    """A CHECK THAT FIRES ON CORRECT OUTPUT IS WORSE THAN NO CHECK.

    A first version stripped the literal "<div" and missed
    `<div xmlns="...">`, so it reported an unescaped ">" on every resource.
    That is the second cry-wolf check written in this session -- the other was
    `em.sanity` -- which is why it now has its own test.
    """
    for name in ("A01_clean", "oru_multiple_obx", "sparse_pid"):
        for res in _mapped(name):
            assert N.check(N.build(res)) == []


# ------------------------------------------------- the coding-system fix
def test_an_uncoded_value_becomes_text_only():
    """A CODE WITH NO SYSTEM HAS NO DEFINED MEANING.

    This feed sends `NEG^No growth` with no OBX-5.3. Emitting
    `coding: [{"code": "NEG"}]` asserts that NEG is a code without saying
    whose -- and NEG means different things in different labs' dictionaries.
    """
    obs = [r for r in _mapped("oru_multiple_obx")
           if r["resourceType"] == "Observation"
           and "valueCodeableConcept" in r]
    assert obs, "no coded observation in the fixture"
    for o in obs:
        concept = o["valueCodeableConcept"]
        assert concept.get("text")
        for coding in concept.get("coding", []):
            assert coding.get("system"), \
                "a coding without a system is meaningless"


def test_a_known_mnemonic_maps_to_a_real_uri():
    assert mapper._code_system("LN") == "http://loinc.org"
    assert mapper._code_system("SCT") == "http://snomed.info/sct"


def test_an_unknown_mnemonic_becomes_a_namespaced_urn():
    """A bare mnemonic like "L" is not a URI. Passing it through raw produces
    the same class of error as `urn:oid:MAIN_HOSP` did."""
    got = mapper._code_system("L")
    assert got.startswith("urn:healthcare-hm:")
    assert got != "L"
