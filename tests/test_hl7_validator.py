"""What the official HL7 validator found, pinned so it cannot come back.

The first three groups need NO Java and always run. Each pins a bug that was
structurally perfect JSON -- the R4B model check passed all of them -- and
still wrong in a way that matters.

The run at the bottom skips unless the JDK and validator jar are present
(see TOOLCHAIN.md).
"""

import json
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import feed
import hl7v2
import mapper
import toolchain


def _map(name):
    return mapper.map_message(hl7v2.parse(feed.GOLDEN[name]))


# ------------------------------------------------------- identifier systems
def test_a_local_assigning_authority_is_not_wrapped_in_urn_oid():
    """REGRESSION -- 12 of 28 resources carried `urn:oid:MAIN_HOSP`.

    HL7 v2 assigning authorities are usually local mnemonics. An identifier
    system is what makes two MRNs comparable or not, so a malformed one
    silently makes every identifier from that facility incomparable with
    anything -- including itself under a different spelling.
    """
    system = mapper._assigning_authority_system("MAIN_HOSP")
    assert not system.startswith("urn:oid:")
    assert system == "urn:healthcare-hm:v2-assigning-authority:MAIN_HOSP"


def test_a_genuine_oid_is_still_expressed_as_urn_oid():
    """The fix must not discard the case it was written for."""
    assert mapper._assigning_authority_system("2.16.840.1.113883.19.5") == \
        "urn:oid:2.16.840.1.113883.19.5"


@pytest.mark.parametrize("value,expected", [
    ("2.16.840.1.113883.19.5", True),
    ("1.2.840.10008", True),
    ("MAIN_HOSP", False),
    ("WEST_CAMPUS", False),
    ("", False),
    ("12345", False),          # a single arc is not an OID
])
def test_oid_detection(value, expected):
    assert mapper._is_oid(value) is expected


# ---------------------------------------------------------- extension URLs
def test_extension_canonicals_are_not_on_example_org():
    """REGRESSION -- 9 of 28 resources used example.org canonicals.

    example.org is reserved for documentation. An extension canonical is an
    IDENTITY, so one published there can never be resolved by anybody, and the
    validator rejects it outright.
    """
    for url in (mapper.Z_EXTENSION_URL, mapper.SEX_EXTENSION_URL):
        assert "example.org" not in url
        assert url.startswith("urn:healthcare-hm:")


def test_both_extensions_have_a_structure_definition():
    """Moving off example.org left "extension could not be found", which was
    correct -- nothing resolved the canonical. These make it resolvable."""
    conf = os.path.join(ROOT, "conformance")
    urls = set()
    for name in os.listdir(conf):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(conf, name), encoding="utf-8") as fh:
            sd = json.load(fh)
        assert sd["resourceType"] == "StructureDefinition"
        assert sd["type"] == "Extension"
        assert sd["fhirVersion"] == "4.0.1"
        urls.add(sd["url"])
    assert {mapper.Z_EXTENSION_URL, mapper.SEX_EXTENSION_URL} <= urls


# ------------------------------------------------------------- terminology
def test_the_v2_label_does_not_become_a_code_system_display():
    """REGRESSION, AND THE ONE A SCHEMA CHECK CANNOT REACH.

    OBX-3.2 carries the sending system's label -- "GLUCOSE". Copying it into
    `coding.display` asserts that LOINC 2345-7 is displayed as "GLUCOSE", which
    LOINC does not say; its display is "Glucose [Mass/volume] in Serum or
    Plasma". The JSON is structurally perfect either way.
    """
    obs = [r for r in _map("oru_multiple_obx").resources
           if r["resourceType"] == "Observation"]
    assert obs
    for o in obs:
        for coding in o["code"]["coding"]:
            assert "display" not in coding, \
                "coding.display belongs to the code system, not the message"


def test_the_v2_label_is_preserved_in_text():
    """It is not thrown away -- `text` is exactly the field for what the
    source actually said, and provenance matters."""
    obs = [r for r in _map("oru_multiple_obx").resources
           if r["resourceType"] == "Observation"]
    assert obs
    assert any(o["code"].get("text") for o in obs)


# -------------------------------------------------------------- the run
java_only = pytest.mark.skipif(
    not (toolchain.java_exe() and toolchain.jar("validator_cli.jar")),
    reason="no JDK/validator; see TOOLCHAIN.md")


@java_only
@pytest.mark.slow
def test_every_resource_passes_the_official_validator():
    """The whole point. Slow -- the validator loads the R4 packages."""
    import run_hl7_validator as V

    target = tempfile.mkdtemp(prefix="se1-fhir-test-")
    n = V.write_resources(target)
    summary, raw = V.validate(target)
    assert summary is not None, raw
    assert summary["errors"] == [], summary["errors"][:5]
    assert summary["files_ok"] == n
    assert summary["files_failed"] == 0
