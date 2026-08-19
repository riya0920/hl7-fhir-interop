"""The v2 feed simulator, and the golden corpus of deliberately nasty messages.

Clean v2 does not exist. Every message here reproduces something a real
interface engine meets in its first month, and each is named so a test failure
says what broke rather than which index in a list.

The GOLDEN corpus doubles as the snapshot-test fixture: each case has an
expected outcome recorded in `EXPECTATIONS`, so "the mapper still handles
escaped characters" is a test rather than a memory.
"""

from __future__ import annotations

CR = "\r"


def _msg(*segments):
    return CR.join(segments) + CR


def seg(name, fields):
    """Build a segment from {field_number: value}, 1-based.

    Hand-counting pipe characters is how people get v2 wrong, and I got it
    wrong writing this file: PV1-19 (visit number) landed at PV1-18 because I
    miscounted a run of eleven empty fields, so every encounter was keyed by
    message control id instead of visit number. The golden check caught it.
    Placing fields by NUMBER makes that class of error impossible.
    """
    top = max(fields)
    out = [""] * top
    for n, v in fields.items():
        out[n - 1] = v
    return name + "|" + "|".join(out)


# ---------------------------------------------------------------------------
GOLDEN = {}

GOLDEN["A01_clean"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240612101500||ADT^A01|MSG00001|P|2.5.1",
    r"EVN|A01|20240612101500",
    r"PID|1||1000001^^^MAIN_HOSP^MR||SMITH^JANE^Q||19560312|F|||17 ELM ST^^SPRINGFIELD^OH^45501||(555)555-0142",
    seg("PV1", {1: "1", 2: "I", 3: "3W^312^01", 7: "1234^JONES^ALAN",
                19: "V0001", 44: "20240612101500"}),
)

GOLDEN["A03_discharge"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240615140000||ADT^A03|MSG00002|P|2.5.1",
    r"EVN|A03|20240615140000",
    r"PID|1||1000001^^^MAIN_HOSP^MR||SMITH^JANE^Q||19560312|F",
    seg("PV1", {1: "1", 2: "I", 3: "3W^312^01", 7: "1234^JONES^ALAN",
                19: "V0001", 44: "20240612101500", 45: "20240615140000"}),
)

# An update for a patient we have never seen. Arrives BEFORE its admit.
GOLDEN["A08_before_A01"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240701090000||ADT^A08|MSG00003|P|2.5.1",
    r"EVN|A08|20240701090000",
    r"PID|1||2000002^^^MAIN_HOSP^MR||OKONKWO^CHIDINMA||19801122|F|||9 OAK AVE^^RIVERSIDE^CA^92501",
    seg("PV1", {1: "1", 2: "I", 3: "2E^210^02", 7: "5678^PATEL^R",
                19: "V0002"}),
)

# Escaped delimiters inside values: a company with & in the name, a note with |
GOLDEN["escaped_characters"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240702090000||ADT^A01|MSG00004|P|2.5.1",
    r"PID|1||3000003^^^MAIN_HOSP^MR||SMITH \T\ JONES^ROBERT||19700101|M|||1 A\S\B PLAZA^^BRISTOL^PA^19007",
    r"PV1|1|O|CLINIC",
    r"ZPD|1|note with a \F\ pipe and a \E\ backslash",
)

# Nonstandard Z-segments carrying site-specific data
GOLDEN["z_segments"] = _msg(
    r"MSH|^~\&|CERNER|WEST_CAMPUS|INTEROP|RECEIVER|20240703090000||ADT^A01|MSG00005|P|2.5.1",
    r"PID|1||4000004^^^WEST_CAMPUS^MR||GARCIA^MARIA||19650815|F",
    r"PV1|1|I|5N^501^01",
    r"ZIN|1|SELFPAY|NO_COVERAGE_ON_FILE",
    r"ZCS|1|CASE_MGR^BROWN^T|HIGH_RISK",
)

# Sparse PID: no name, no DOB, no sex, no assigning authority on the MRN
GOLDEN["sparse_pid"] = _msg(
    r"MSH|^~\&|LAB_SYS|OUTREACH|INTEROP|RECEIVER|20240704090000||ADT^A01|MSG00006|P|2.5.1",
    r"PID|1||5000005|||||",
    r"PV1|1|O",
)

# Legacy sex code 'A' (ambiguous), which FHIR gender cannot express
GOLDEN["legacy_sex_code"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240705090000||ADT^A01|MSG00007|P|2.5.1",
    r"PID|1||6000006^^^MAIN_HOSP^MR||LEE^SAM||19920204|A",
    r"PV1|1|O|CLINIC",
)

# Repeated OBX segments, mixed value types, abnormal flags, reference ranges
GOLDEN["oru_multiple_obx"] = _msg(
    r"MSH|^~\&|LAB_SYS|MAIN_HOSP|INTEROP|RECEIVER|20240706083000||ORU^R01|MSG00008|P|2.5.1",
    r"PID|1||1000001^^^MAIN_HOSP^MR||SMITH^JANE^Q||19560312|F",
    seg("PV1", {1: "1", 2: "I", 3: "3W^312^01", 19: "V0001"}),
    r"OBR|1|ORD123|ACC456|24323-8^COMPREHENSIVE METABOLIC PANEL^LN|||20240706080000",
    r"OBX|1|NM|2345-7^GLUCOSE^LN||142|mg/dL|70-99|H|||F|||20240706080000",
    r"OBX|2|NM|2160-0^CREATININE^LN||1.1|mg/dL|0.6-1.3|N|||F|||20240706080000",
    r"OBX|3|NM|2951-2^SODIUM^LN||128|mmol/L|136-145|LL|||F|||20240706080000",
    r"OBX|4|CE|600-7^CULTURE^LN||NEG^No growth|||N|||F|||20240706080000",
)

# OBX-8 says H, but the value sits inside the reference range the sender gave.
# The interop question: whose truth wins?
GOLDEN["flag_disagrees_with_range"] = _msg(
    r"MSH|^~\&|LAB_SYS|MAIN_HOSP|INTEROP|RECEIVER|20240707083000||ORU^R01|MSG00009|P|2.5.1",
    r"PID|1||1000001^^^MAIN_HOSP^MR||SMITH^JANE^Q||19560312|F",
    r"OBR|1|ORD124|ACC457|24323-8^CMP^LN|||20240707080000",
    r"OBX|1|NM|2345-7^GLUCOSE^LN||88|mg/dL|70-99|H|||F|||20240707080000",
)

# A repeated field (PID-3 with two identifiers) using the repetition separator
GOLDEN["repeated_identifiers"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240708090000||ADT^A01|MSG00010|P|2.5.1",
    r"PID|1||7000007^^^MAIN_HOSP^MR~SSN123456^^^SSA^SS||NAKAMURA^KEN||19881010|M",
    r"PV1|1|O|CLINIC",
)

# A40 patient merge: 3000003 is merged INTO 1000001. PID-3 carries the
# SURVIVOR, MRG-1 carries the record being retired. Getting these the wrong
# way round merges the wrong direction and is undetectable afterwards.
GOLDEN["A40_merge"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240710090000||ADT^A40|MSG00011|P|2.5.1",
    r"EVN|A40|20240710090000",
    r"PID|1||1000001^^^MAIN_HOSP^MR||SMITH^JANE^Q||19560312|F",
    r"MRG|3000003^^^MAIN_HOSP^MR",
)

# A second merge that CHAINS onto the first: 4000004 -> 3000003, which has
# already been merged into 1000001. Resolution must follow to the end.
GOLDEN["A40_chained"] = _msg(
    r"MSH|^~\&|EPIC|MAIN_HOSP|INTEROP|RECEIVER|20240711090000||ADT^A40|MSG00012|P|2.5.1",
    r"EVN|A40|20240711090000",
    r"PID|1||3000003^^^MAIN_HOSP^MR||SMITH \T\ JONES^ROBERT||19700101|M",
    r"MRG|4000004^^^WEST_CAMPUS^MR",
)

# Malformed: no MSH at all
GOLDEN["malformed_no_msh"] = "PID|1||9999999^^^X^MR||BROKEN^MESSAGE" + CR

# Malformed: MSH truncated before the encoding characters
GOLDEN["malformed_short_msh"] = "MSH|^~" + CR

# Duplicate of A01_clean -- same MSH-10, must be ignored idempotently
GOLDEN["duplicate_A01"] = GOLDEN["A01_clean"]


# ---------------------------------------------------------------------------
# What each case must do. This is the snapshot contract.
# ---------------------------------------------------------------------------
EXPECTATIONS = {
    "A01_clean": {"ack": "AA", "patient_id": "pat-1000001",
                  "family": "SMITH", "gender": "female",
                  "identifier_system": "urn:oid:MAIN_HOSP"},
    "A03_discharge": {"ack": "AA", "encounter_status": "finished"},
    "A08_before_A01": {"ack": "AA", "patient_id": "pat-2000002",
                       "note": "upserted despite no prior admit"},
    "escaped_characters": {"ack": "AA", "family": "SMITH & JONES",
                           "address_line": "1 A^B PLAZA",
                           "note": "escapes resolved AFTER delimiter splitting"},
    "z_segments": {"ack": "AA", "z_preserved": 2},
    "sparse_pid": {"ack": "AA", "gender": "unknown",
                   "identifier_system": "urn:oid:2.16.840.1.113883.19.5.99999.1",
                   "note": "no assigning authority -> configured default"},
    "legacy_sex_code": {"ack": "AA", "gender": "other",
                        "original_sex_code": "A"},
    "oru_multiple_obx": {"ack": "AA", "observations": 4,
                         "interpretations": ["H", "N", "LL", "N"]},
    "flag_disagrees_with_range": {"ack": "AA", "interpretation": "H",
                                  "disagreements": 1,
                                  "note": "sender's flag is emitted unchanged"},
    "repeated_identifiers": {"ack": "AA", "patient_id": "pat-7000007"},
    "malformed_no_msh": {"ack": "AR", "dead_lettered": True},
    "malformed_short_msh": {"ack": "AR", "dead_lettered": True},
    "duplicate_A01": {"ack": "AA", "duplicate": True},
    "A40_merge": {"ack": "AA", "merges": "pat-3000003 into pat-1000001"},
    "A40_chained": {"ack": "AA",
                    "note": "chains: 4000004 -> 3000003 -> 1000001"},
}

# Order matters: A08 arrives before its A01, and the duplicate arrives last.
FEED_ORDER = [
    "A01_clean", "A08_before_A01", "escaped_characters", "z_segments",
    "sparse_pid", "legacy_sex_code", "repeated_identifiers",
    "oru_multiple_obx", "flag_disagrees_with_range", "A03_discharge",
    "malformed_no_msh", "malformed_short_msh", "duplicate_A01",
    "A40_merge", "A40_chained",
]


def feed():
    """Yield (name, raw_message) in the order a real feed would deliver them."""
    for name in FEED_ORDER:
        yield name, GOLDEN[name]
