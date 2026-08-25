"""HL7 v2 -> FHIR R4. The craft core.

Every decision here is written down in docs/MAPPING.md. The awkward cases are
the point -- a mapping that only handles the fields that map cleanly is the
easy 30% of the work, and the other 70% is deciding what to do about the rest
and being able to defend it.

THE AWKWARD CASES, DECIDED
--------------------------

PID-3 identifier -> Patient.identifier WITH A SYSTEM URI.
    An MRN without its assigning authority is not an identifier, it is a
    number. Two hospitals both have an MRN 1234567. PID-3.4 carries the
    assigning authority and is mapped to `Identifier.system`; where the sender
    omits it, a configured default namespace is used and the fact is recorded,
    because silently emitting a system-less identifier makes downstream
    matching unsafe in a way nobody notices until a merge.

PID-8 legacy sex codes -> Patient.gender + an extension.
    v2 allows M, F, O, U, A (ambiguous) and N (not applicable). FHIR
    administrative gender allows male, female, other, unknown. A and N both
    collapse to `other`/`unknown`, which LOSES information, so the original
    code is preserved in an extension. This also keeps administrative gender
    distinct from clinical sex, which are different things that v2 conflates.

OBX-8 abnormal flag -> Observation.interpretation, TRUSTING THE SENDER.
    If OBX-8 says H and the value in OBX-7's range looks normal, we emit H
    anyway and do not recompute. The sender's laboratory knows things we do
    not: their analyser, their reference population, their delta checks,
    whether the range in the message is the one actually applied. Interop
    humility -- we do not own the clinical truth, and a receiver that silently
    "corrects" a lab's flag is manufacturing a clinical assertion. The
    disagreement is worth surfacing to a human, so it is COUNTED and reported
    rather than resolved.

Z-SEGMENTS -> preserved in a raw-passthrough extension, never dropped.
    A Z-segment is where a site puts the thing its workflow depends on.
    Silently discarding it is data loss that surfaces months later.
"""

from __future__ import annotations

import re

MRN_SYSTEM_DEFAULT = "urn:oid:2.16.840.1.113883.19.5.99999.1"
LOINC = "http://loinc.org"
V2_TABLE_0001 = "http://terminology.hl7.org/CodeSystem/v2-0001"
INTERPRETATION = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"
# EXTENSION CANONICALS ARE URNs, NOT example.org URLs.
#
# The official HL7 validator rejects example.org outright: "Example URLs are
# not allowed in this context". That is not pedantry -- an extension canonical
# is an identity, and example.org is reserved for documentation, so an
# extension published under it can never be resolved by anybody.
#
# A URN under a namespace this project controls is honest: it is unambiguous,
# it is not pretending to be dereferenceable, and it does not squat on a
# reserved domain. The validator still reports that the StructureDefinition
# cannot be FOUND, which is correct and is a separate, larger gap -- publishing
# definitions needs an implementation guide.
Z_EXTENSION_URL = "urn:healthcare-hm:fhir:extension:v2-z-segment"
SEX_EXTENSION_URL = "urn:healthcare-hm:fhir:extension:v2-pid8-original"

GENDER_MAP = {"M": "male", "F": "female", "O": "other", "U": "unknown",
              "A": "other", "N": "other", "": "unknown"}

# v2 table 0078 abnormal flags -> v3 ObservationInterpretation
INTERPRETATION_MAP = {
    "H": ("H", "High"), "L": ("L", "Low"),
    "HH": ("HH", "Critical high"), "LL": ("LL", "Critical low"),
    "N": ("N", "Normal"), "A": ("A", "Abnormal"), "AA": ("AA", "Critical abnormal"),
    ">": ("H", "High"), "<": ("L", "Low"),
}


class MappingResult:
    def __init__(self):
        self.resources = []
        self.warnings = []
        self.flag_disagreements = []


def _ts(v2ts):
    """v2 TS (YYYYMMDDHHMMSS) -> FHIR dateTime. Partial precision is kept as
    partial precision rather than being padded with a fake midnight."""
    if not v2ts:
        return None
    s = re.sub(r"[^0-9]", "", str(v2ts))
    if len(s) < 4:
        return None
    if len(s) == 4:
        return s
    if len(s) == 6:
        return f"{s[:4]}-{s[4:6]}"
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    out = f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[8:10]}:{s[10:12] or '00'}"
    if len(s) >= 14:
        out += f":{s[12:14]}"
    return out + "Z"


def _is_oid(value):
    """A dotted-numeric OID, per ISO/IEC 8824. `MAIN_HOSP` is not one."""
    parts = str(value).split(".")
    return len(parts) > 1 and all(p.isdigit() for p in parts)


def _assigning_authority_system(assigning):
    """Turn HL7 v2 PID-3.4 into an identifier system URI.

    THE OLD VERSION WRAPPED EVERYTHING IN `urn:oid:`. HL7 v2 assigning
    authorities are very often local mnemonics -- `MAIN_HOSP`, `WEST_CAMPUS` --
    and `urn:oid:MAIN_HOSP` is not a valid OID URN. The official HL7 validator
    flags it ("OIDs must be valid"), and it was the single most common error in
    this project's output: 12 of 28 resources.

    It matters beyond conformance. An identifier system is what makes two MRNs
    comparable or not; a malformed one silently makes every identifier from
    that facility incomparable with anything else, including itself under a
    different spelling.

    A non-OID authority now becomes a URN in a namespace this project owns,
    which is a real, stable, distinguishable system URI.
    """
    if not assigning:
        return MRN_SYSTEM_DEFAULT
    if _is_oid(assigning):
        return f"urn:oid:{assigning}"
    return f"urn:healthcare-hm:v2-assigning-authority:{assigning}"


V2_CODE_SYSTEMS = {
    "LN": "http://loinc.org", "LOINC": "http://loinc.org",
    "SCT": "http://snomed.info/sct", "SNM": "http://snomed.info/sct",
    "CPT": "http://www.ama-assn.org/go/cpt",
    "I10": "http://hl7.org/fhir/sid/icd-10-cm",
}


def _code_system(mnemonic):
    """v2 coding-system mnemonic -> a URI.

    An unknown mnemonic becomes a namespaced URN rather than being passed
    through raw. A bare mnemonic like "L" is not a URI, and emitting it as one
    produces the same class of error as `urn:oid:MAIN_HOSP` did: a system
    identifier that cannot be resolved or compared.
    """
    key = (mnemonic or "").strip().upper()
    if key in V2_CODE_SYSTEMS:
        return V2_CODE_SYSTEMS[key]
    return "urn:healthcare-hm:v2-coding-system:%s" % key


def _z_extensions(msg):
    return [{"url": Z_EXTENSION_URL,
             "valueString": seg.name + "|" + "|".join(seg._fields)}
            for seg in msg.z_segments]


def map_patient(msg, result):
    pid = msg.first("PID")
    if pid is None:
        result.warnings.append("no PID segment; cannot build Patient")
        return None

    mrn = pid.component(3, 1)
    assigning = pid.component(3, 4)
    if not assigning:
        result.warnings.append(
            f"PID-3.4 assigning authority absent for MRN {mrn!r}; "
            f"defaulting to the configured namespace")
    system = _assigning_authority_system(assigning)

    family = pid.component(5, 1)
    given = pid.component(5, 2)
    middle = pid.component(5, 3)

    raw_sex = (pid.field(8) or "").strip().upper()
    gender = GENDER_MAP.get(raw_sex, "unknown")

    patient = {
        "resourceType": "Patient",
        "id": f"pat-{mrn}" if mrn else "pat-unknown",
        "identifier": [{
            "use": "usual", "system": system, "value": mrn,
            "type": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/v2-0203",
                "code": "MR", "display": "Medical record number"}]},
        }],
        "gender": gender,
    }

    # NAME IS OMITTED ENTIRELY WHEN PID-5 CARRIES NOTHING.
    #
    # The obvious version of this built the HumanName unconditionally, which
    # produced `{"use": "official", "family": "", "given": []}` for a sparse
    # PID. That is not conformant R4 on two counts: the `string` type requires
    # at least one non-blank character, so `family: ""` is invalid; and an
    # empty repeating element must be absent rather than `[]`.
    #
    # It is also wrong in a way that matters downstream. An empty HumanName
    # asserts "this patient has a name, and it is blank"; a receiver has to
    # decide what to display for it, and some will happily render a blank.
    # ABSENCE says "the source told us nothing", which is the true statement.
    #
    # Found by validating the mapper output against the R4B models -- the
    # hand-built resources had never been checked against a FHIR schema.
    given_names = [g for g in (given, middle) if g]
    if family or given_names:
        name = {"use": "official"}
        if family:
            name["family"] = family
        if given_names:
            name["given"] = given_names
        patient["name"] = [name]
    else:
        result.warnings.append(
            "PID-5 carries no name; Patient.name omitted rather than emitted "
            "empty, because an empty HumanName asserts a blank name rather "
            "than an unknown one")
    dob = _ts(pid.field(7))
    if dob:
        patient["birthDate"] = dob[:10]
    if raw_sex and raw_sex not in ("M", "F"):
        # A and N carry meaning FHIR administrative gender cannot express
        patient["_gender"] = {"extension": [
            {"url": SEX_EXTENSION_URL, "valueCode": raw_sex}]}
        result.warnings.append(
            f"PID-8 {raw_sex!r} has no exact FHIR administrative gender; "
            f"mapped to {gender!r} and the original preserved in an extension")

    addr = pid.component(11, 1)
    if addr:
        patient["address"] = [{
            "line": [addr], "city": pid.component(11, 3),
            "state": pid.component(11, 4), "postalCode": pid.component(11, 5)}]
    phone = pid.field(13)
    if phone:
        patient["telecom"] = [{"system": "phone",
                               "value": pid.component(13, 1)}]
    ext = _z_extensions(msg)
    if ext:
        patient["extension"] = ext
    return patient


def map_encounter(msg, patient_id, result):
    pv1 = msg.first("PV1")
    if pv1 is None:
        return None
    msh = msg.first("MSH")
    visit = pv1.component(19, 1) or msg.control_id
    trigger = msg.message_type[1]
    status = {"A01": "in-progress", "A03": "finished",
              "A08": "in-progress", "A02": "in-progress"}.get(trigger, "unknown")
    enc = {
        "resourceType": "Encounter",
        "id": f"enc-{visit}",
        "status": status,
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                  "code": {"I": "IMP", "O": "AMB", "E": "EMER"}.get(
                      pv1.field(2), "IMP")},
        "subject": {"reference": f"Patient/{patient_id}"},
        "identifier": [{"system": "urn:oid:2.16.840.1.113883.19.5.99999.2",
                        "value": visit}],
    }
    start = _ts(pv1.field(44))
    end = _ts(pv1.field(45))
    period = {}
    if start:
        period["start"] = start
    if end:
        period["end"] = end
    if period:
        enc["period"] = period
    loc = pv1.component(3, 1)
    if loc:
        enc["location"] = [{"location": {"display": loc}}]
    ext = _z_extensions(msg)
    if ext:
        enc["extension"] = ext
    return enc


_RANGE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*$")


def map_observations(msg, patient_id, encounter_id, result):
    out = []
    for i, obx in enumerate(msg.all("OBX")):
        value_type = obx.field(2)
        code = obx.component(3, 1)
        display = obx.component(3, 2)
        system = obx.component(3, 3)
        raw_value = obx.field(5)
        units = obx.component(6, 1)
        ref_range = obx.field(7)
        flag = (obx.field(8) or "").strip().upper()
        status_code = (obx.field(11) or "F").upper()

        obs = {
            "resourceType": "Observation",
            "id": f"obs-{msg.control_id}-{i}",
            "status": {"F": "final", "P": "preliminary", "C": "corrected",
                       "X": "cancelled"}.get(status_code, "unknown"),
            # `coding.display` BELONGS TO THE CODE SYSTEM, NOT TO THE MESSAGE.
            #
            # OBX-3.2 carries the sending system's label -- "GLUCOSE",
            # "SODIUM". Copying it into `coding.display` asserts that LOINC
            # 2345-7 is displayed as "GLUCOSE", which LOINC does not say; its
            # display is "Glucose [Mass/volume] in Serum or Plasma". The
            # official HL7 validator catches this as a terminology error, and
            # no schema check can, because the JSON is structurally perfect.
            #
            # The v2 label is not thrown away -- `text` is exactly the field
            # for "what the source actually said", and keeping it there
            # preserves the provenance without making a false claim about the
            # code system.
            "code": {"coding": [{
                "system": LOINC if system in ("LN", "LOINC", "") else system,
                "code": code}], "text": display or code},
            "subject": {"reference": f"Patient/{patient_id}"},
        }
        if encounter_id:
            obs["encounter"] = {"reference": f"Encounter/{encounter_id}"}
        eff = _ts(obx.field(14)) or _ts(msg.first("OBR").field(7)
                                        if msg.first("OBR") else None)
        if eff:
            obs["effectiveDateTime"] = eff

        if value_type == "NM" and raw_value not in ("", None):
            try:
                obs["valueQuantity"] = {
                    "value": float(raw_value), "unit": units,
                    "system": "http://unitsofmeasure.org", "code": units}
            except ValueError:
                obs["valueString"] = raw_value
                result.warnings.append(
                    f"OBX-2 says NM but OBX-5 {raw_value!r} is not numeric; "
                    f"emitted as valueString")
        elif value_type == "CE":
            # A CODE WITH NO SYSTEM HAS NO DEFINED MEANING.
            #
            # OBX-5.3 carries the coding system for a coded value, and it is
            # frequently absent -- this feed sends `NEG^No growth` with no
            # third component at all. Emitting `coding: [{"code": "NEG"}]`
            # then asserts that "NEG" is a code, without saying whose, which
            # the official HL7 validator flags and which is genuinely
            # meaningless: NEG means different things in different labs'
            # dictionaries.
            #
            # So a coding is emitted only when the source names a system.
            # Otherwise the value becomes TEXT ONLY, which says exactly what
            # happened -- the sender transmitted an uncoded label -- and loses
            # nothing, because there was never a resolvable code to lose.
            value_system = obx.component(5, 3)
            concept = {"text": obx.component(5, 2) or obx.component(5, 1)}
            if value_system:
                concept["coding"] = [{
                    "system": _code_system(value_system),
                    "code": obx.component(5, 1)}]
            obs["valueCodeableConcept"] = concept
        elif raw_value:
            obs["valueString"] = raw_value

        if ref_range:
            rr = {"text": ref_range}
            m = _RANGE.match(ref_range)
            if m:
                rr["low"] = {"value": float(m.group(1)), "unit": units}
                rr["high"] = {"value": float(m.group(2)), "unit": units}
            obs["referenceRange"] = [rr]

        if flag:
            mapped = INTERPRETATION_MAP.get(flag)
            if mapped:
                obs["interpretation"] = [{"coding": [{
                    "system": INTERPRETATION, "code": mapped[0],
                    "display": mapped[1]}], "text": flag}]
            else:
                obs["interpretation"] = [{"text": flag}]
                result.warnings.append(f"unmapped OBX-8 abnormal flag {flag!r}")

            # Surface, do NOT resolve, a disagreement between the sender's flag
            # and the range they sent with it.
            m = _RANGE.match(ref_range or "")
            if m and "valueQuantity" in obs and flag in ("H", "L", "HH", "LL"):
                lo, hi = float(m.group(1)), float(m.group(2))
                v = obs["valueQuantity"]["value"]
                if lo <= v <= hi:
                    result.flag_disagreements.append({
                        "observation": obs["id"], "code": code, "value": v,
                        "range": ref_range, "flag": flag,
                        "action": "emitted the sender's flag unchanged"})
        out.append(obs)
    return out


def map_message(msg):
    """Map one parsed v2 message to FHIR resources."""
    result = MappingResult()
    msg_type, trigger = msg.message_type

    patient = map_patient(msg, result)
    if patient is None:
        return result
    result.resources.append(patient)

    encounter = map_encounter(msg, patient["id"], result)
    if encounter:
        result.resources.append(encounter)

    if msg_type == "ORU":
        obs = map_observations(msg, patient["id"],
                               encounter["id"] if encounter else None, result)
        result.resources.extend(obs)
    return result
