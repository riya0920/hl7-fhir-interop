"""Tests for framing, parsing, mapping, authorisation, and the audit log.

The tests that matter most are the negative ones. A portal that shows the right
patient their own data is easy; the property worth proving is that it CANNOT
show them anybody else's, and that every attempt either way left a record.
"""

import os
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import feed
import hl7v2
import mapper
import mllp
from ingest import Ingestor
from store import AccessDenied, Principal, Store


# ---------------------------------------------------------------------------
# MLLP framing
# ---------------------------------------------------------------------------
def test_framer_extracts_a_single_message():
    f = mllp.MllpFramer()
    assert f.feed(mllp.wrap("MSH|^~\\&|A")) == [b"MSH|^~\\&|A"]


def test_framer_handles_split_and_coalesced_reads():
    """MLLP is a STREAM protocol. One recv() is not one message, and code that
    assumes it is works in testing and fails under load."""
    payload = mllp.wrap("MSH|^~\\&|ONE") + mllp.wrap("MSH|^~\\&|TWO")
    # split at every possible boundary; the framer must be indifferent
    for cut in range(1, len(payload)):
        f = mllp.MllpFramer()
        got = f.feed(payload[:cut]) + f.feed(payload[cut:])
        assert got == [b"MSH|^~\\&|ONE", b"MSH|^~\\&|TWO"], f"split at {cut}"


def test_framer_holds_an_incomplete_message_until_the_end_block():
    f = mllp.MllpFramer()
    assert f.feed(b"\x0bMSH|partial") == []
    assert f.pending_bytes > 0
    assert f.feed(b" more\x1c\x0d") == [b"MSH|partial more"]


def test_framer_discards_junk_before_a_start_block():
    f = mllp.MllpFramer()
    assert f.feed(b"garbage" + mllp.wrap("MSH|ok")) == [b"MSH|ok"]
    assert f.discarded_leading_bytes == len(b"garbage")


def test_framer_refuses_an_unbounded_message():
    """Without this, a sender that never emits an end block exhausts memory."""
    f = mllp.MllpFramer(max_message_bytes=64)
    with pytest.raises(ValueError):
        f.feed(b"\x0b" + b"A" * 200)


def test_mllp_round_trip_over_a_real_socket():
    server = mllp.MllpServer(lambda payload: "MSH|ACK\rMSA|AA|1\r").start()
    try:
        with mllp.MllpClient(port=server.port) as c:
            assert "MSA|AA" in c.send("MSH|^~\\&|TEST")
            assert "MSA|AA" in c.send("MSH|^~\\&|TEST2")
    finally:
        server.stop()
    assert server.messages_received == 2


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def test_msh_field_numbering_is_preserved():
    """MSH-1 IS the field separator and MSH-2 IS the encoding characters, so a
    naive split shifts every later field by one."""
    m = hl7v2.parse(feed.GOLDEN["A01_clean"])
    msh = m.first("MSH")
    assert msh.field(1) == "|"
    assert msh.field(2) == "^~\\&"
    assert msh.field(3) == "EPIC"
    assert msh.field(10) == "MSG00001"
    assert m.message_type == ("ADT", "A01")


def test_escapes_are_resolved_after_splitting_not_before():
    """Unescaping first turns a literal \\F\\ into a | that then splits the
    field in half -- silently corrupting the message into one that still
    parses, which is the worst kind of bug."""
    m = hl7v2.parse(feed.GOLDEN["escaped_characters"])
    pid = m.first("PID")
    assert pid.component(5, 1) == "SMITH & JONES"
    assert pid.component(11, 1) == "1 A^B PLAZA"
    z = m.first("ZPD")
    assert "\\F\\" in z.field(2)      # raw field is untouched
    assert hl7v2.unescape(z.field(2), m.encoding) == \
        "note with a | pipe and a \\ backslash"


def test_escape_round_trip():
    enc = hl7v2.parse(feed.GOLDEN["A01_clean"]).encoding
    for original in ["a|b", "a^b", "a&b", "a~b", "a\\b", "plain"]:
        assert hl7v2.unescape(hl7v2.escape(original, enc), enc) == original


def test_repetition_separator_is_honoured():
    m = hl7v2.parse(feed.GOLDEN["repeated_identifiers"])
    pid = m.first("PID")
    assert len(pid.repeats(3)) == 2
    assert pid.component(3, 1, repeat=0) == "7000007"
    assert pid.component(3, 1, repeat=1) == "SSN123456"


def test_z_segments_are_exposed_not_dropped():
    m = hl7v2.parse(feed.GOLDEN["z_segments"])
    assert [s.name for s in m.z_segments] == ["ZIN", "ZCS"]


def test_messages_without_msh_raise_parse_error():
    with pytest.raises(hl7v2.ParseError):
        hl7v2.parse(feed.GOLDEN["malformed_no_msh"])
    with pytest.raises(hl7v2.ParseError):
        hl7v2.parse(feed.GOLDEN["malformed_short_msh"])


def test_segment_field_access_is_one_based_and_safe_past_the_end():
    m = hl7v2.parse(feed.GOLDEN["sparse_pid"])
    pid = m.first("PID")
    assert pid.field(99) == ""
    assert pid.component(5, 1) == ""


# ---------------------------------------------------------------------------
# Mapping -- the golden corpus as snapshot contract
# ---------------------------------------------------------------------------
def _map(name):
    return mapper.map_message(hl7v2.parse(feed.GOLDEN[name]))


def test_mrn_carries_a_system_uri():
    """An MRN without its assigning authority is a number, not an identifier.
    Two hospitals both have an MRN 1234567."""
    pat = _map("A01_clean").resources[0]
    ident = pat["identifier"][0]
    assert ident["value"] == "1000001"
    assert ident["type"]["coding"][0]["code"] == "MR"
    # NOT urn:oid:MAIN_HOSP. This test used to assert exactly that, which
    # pinned a bug rather than a behaviour -- MAIN_HOSP is a local mnemonic,
    # not an OID, and `urn:oid:MAIN_HOSP` is malformed. The official HL7
    # validator flagged it in 12 of 28 resources.
    assert ident["system"] ==         "urn:healthcare-hm:v2-assigning-authority:MAIN_HOSP"


def test_a_real_oid_assigning_authority_still_becomes_urn_oid():
    """The fix must not throw away the case it was built for: a genuine OID
    in PID-3.4 is still expressed as `urn:oid:`."""
    assert mapper._assigning_authority_system("2.16.840.1.113883.19.5") ==         "urn:oid:2.16.840.1.113883.19.5"
    assert mapper._assigning_authority_system("MAIN_HOSP").startswith(
        "urn:healthcare-hm:")
    assert mapper._is_oid("1.2.840.10008") is True
    assert mapper._is_oid("MAIN_HOSP") is False


def test_missing_assigning_authority_falls_back_and_warns():
    r = _map("sparse_pid")
    assert r.resources[0]["identifier"][0]["system"] == mapper.MRN_SYSTEM_DEFAULT
    assert any("assigning authority" in w for w in r.warnings)


def test_legacy_sex_code_maps_and_preserves_the_original():
    r = _map("legacy_sex_code")
    pat = r.resources[0]
    assert pat["gender"] == "other"
    assert pat["_gender"]["extension"][0]["valueCode"] == "A"
    assert any("PID-8" in w for w in r.warnings)


def test_z_segments_are_preserved_in_an_extension():
    pat = _map("z_segments").resources[0]
    urls = [e["url"] for e in pat["extension"]]
    assert urls == [mapper.Z_EXTENSION_URL] * 2
    assert any("ZIN" in e["valueString"] for e in pat["extension"])


def test_obx_maps_value_units_range_and_interpretation():
    obs = [r for r in _map("oru_multiple_obx").resources
           if r["resourceType"] == "Observation"]
    assert len(obs) == 4
    glucose = obs[0]
    assert glucose["code"]["coding"][0]["system"] == mapper.LOINC
    assert glucose["valueQuantity"]["value"] == 142.0
    assert glucose["valueQuantity"]["unit"] == "mg/dL"
    assert glucose["referenceRange"][0]["low"]["value"] == 70.0
    assert glucose["referenceRange"][0]["high"]["value"] == 99.0
    assert glucose["interpretation"][0]["coding"][0]["code"] == "H"
    assert [o["interpretation"][0]["coding"][0]["code"] for o in obs] == \
        ["H", "N", "LL", "N"]


def test_coded_obx_maps_to_value_codeable_concept():
    obs = [r for r in _map("oru_multiple_obx").resources
           if r["resourceType"] == "Observation"]
    assert obs[3]["valueCodeableConcept"]["text"] == "No growth"


def test_sender_abnormal_flag_is_trusted_and_the_disagreement_recorded():
    """OBX-8 says H while the value sits inside the sender's own range. We
    emit their flag unchanged -- their lab knows their analyser and their
    reference population -- and surface the disagreement for a human."""
    r = _map("flag_disagrees_with_range")
    obs = [x for x in r.resources if x["resourceType"] == "Observation"][0]
    assert obs["interpretation"][0]["coding"][0]["code"] == "H"
    assert len(r.flag_disagreements) == 1
    assert r.flag_disagreements[0]["value"] == 88.0


def test_discharge_sets_encounter_finished_with_a_period_end():
    enc = [r for r in _map("A03_discharge").resources
           if r["resourceType"] == "Encounter"][0]
    assert enc["id"] == "enc-V0001"
    assert enc["status"] == "finished"
    assert enc["period"]["end"].startswith("2024-06-15")


# ---------------------------------------------------------------------------
# Ingestion policy
# ---------------------------------------------------------------------------
@pytest.fixture
def ingested():
    ing = Ingestor(Store())
    for _name, raw in feed.feed():
        ing.handle(raw)
    return ing


def test_duplicate_control_id_is_ignored_idempotently(ingested):
    assert ingested.stats["duplicates"] == 1
    assert ingested.store.count("Patient") == 7


def test_unparseable_messages_are_nakked_and_dead_lettered(ingested):
    assert ingested.stats["dead_lettered"] == 2
    letters = ingested.store.dead_letters()
    assert len(letters) == 2
    for _seq, _cid, _reason, raw in letters:
        assert raw, "the FULL original must be preserved or replay is impossible"


def test_a08_before_a01_is_upserted_rather_than_buffered(ingested):
    assert ingested.store.get_raw("Patient", "pat-2000002") is not None
    assert ingested.stats["out_of_order"] == 1


def test_replay_is_idempotent(ingested):
    """The trap in 'you have 400 dead letters after a source upgrade'. Replaying
    a queue into a pipeline without idempotency double-applies everything."""
    before = ingested.store.count()
    ingested.replay_dead_letters()
    assert ingested.store.count() == before


def test_ack_codes_match_the_golden_expectations():
    ing = Ingestor(Store())
    for name, raw in feed.feed():
        ack = ing.handle(raw)
        code = ack.split("MSA|")[1][:2]
        assert code == feed.EXPECTATIONS[name]["ack"], name


# ---------------------------------------------------------------------------
# Authorisation -- negative cases are the point
# ---------------------------------------------------------------------------
@pytest.fixture
def world(ingested):
    s = ingested.store
    return s, {
        "jane": Principal("jane", "patient", patient_id="pat-1000001"),
        "ken": Principal("ken", "patient", patient_id="pat-7000007"),
        "doc": Principal("doc", "provider", panel={"pat-1000001"}),
        "admin": Principal("admin", "admin"),
    }


def test_patient_can_read_their_own_record(world):
    store, who = world
    assert store.authorised_read(who["jane"], "Patient", "pat-1000001")


def test_patient_a_cannot_read_patient_b(world):
    store, who = world
    with pytest.raises(AccessDenied):
        store.authorised_read(who["jane"], "Patient", "pat-7000007")
    with pytest.raises(AccessDenied):
        store.authorised_read(who["ken"], "Observation", "obs-MSG00008-0")


def test_provider_is_limited_to_their_panel(world):
    store, who = world
    assert store.authorised_read(who["doc"], "Observation", "obs-MSG00008-0")
    with pytest.raises(AccessDenied):
        store.authorised_read(who["doc"], "Patient", "pat-7000007")


def test_admin_has_no_clinical_or_demographic_access(world):
    """Administrative privilege is not clinical privilege."""
    store, who = world
    for rt, rid in [("Observation", "obs-MSG00008-0"), ("Patient", "pat-1000001"),
                    ("Encounter", "enc-V0001")]:
        with pytest.raises(AccessDenied):
            store.authorised_read(who["admin"], rt, rid)


def test_search_never_returns_resources_the_caller_may_not_read(world):
    store, who = world
    page, total = store.authorised_search(who["ken"], "Observation")
    assert page == [] and total == 0
    page, total = store.authorised_search(who["doc"], "Observation")
    assert total == 5


def test_search_paging(world):
    store, who = world
    p1, total = store.authorised_search(who["doc"], "Observation", count=3, offset=0)
    p2, _ = store.authorised_search(who["doc"], "Observation", count=3, offset=3)
    assert total == 5 and len(p1) == 3 and len(p2) == 2
    assert {r["id"] for r in p1} & {r["id"] for r in p2} == set()


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------
def test_audit_completeness_every_read_is_logged(world):
    """Instrumented proof, not a claim: N reads must produce exactly N records."""
    store, who = world
    before = store.audit_count()
    store.authorised_read(who["jane"], "Patient", "pat-1000001")
    store.authorised_read(who["doc"], "Observation", "obs-MSG00008-0")
    with pytest.raises(AccessDenied):
        store.authorised_read(who["ken"], "Patient", "pat-1000001")
    assert store.audit_count() == before + 3, (
        "a denied attempt must also be logged -- it is often the interesting one")


def test_every_searched_resource_is_audited_individually(world):
    """'They ran a search' is not an answer to 'who saw this patient'."""
    store, who = world
    before = store.audit_count()
    page, _total = store.authorised_search(who["doc"], "Observation")
    assert store.audit_count() == before + len(page)


def test_audit_log_cannot_be_modified_or_deleted(world):
    """Append-only enforced by the database, not by convention. A log the
    application can write around is not an audit log, it is a table."""
    store, who = world
    store.authorised_read(who["jane"], "Patient", "pat-1000001")
    with pytest.raises(sqlite3.IntegrityError):
        store.con.execute("UPDATE audit_log SET principal='nobody'")
    with pytest.raises(sqlite3.IntegrityError):
        store.con.execute("DELETE FROM audit_log")


def test_who_viewed_answers_the_privacy_officer_question(world):
    store, who = world
    store.authorised_read(who["jane"], "Patient", "pat-1000001")
    store.authorised_read(who["doc"], "Observation", "obs-MSG00008-0")
    rows = store.who_viewed("pat-1000001")
    principals = {r[1] for r in rows}
    assert {"jane", "doc"} <= principals


def test_break_the_glass_requires_a_reason(world):
    store, _who = world
    er = Principal("er.doc", "provider", panel=set())
    with pytest.raises(AccessDenied):
        store.authorised_read(er, "Patient", "pat-1000001", break_glass=True)
    with pytest.raises(AccessDenied):
        store.authorised_read(er, "Patient", "pat-1000001", break_glass=True,
                              reason="   ")


def test_break_the_glass_works_and_is_flagged(world):
    store, _who = world
    er = Principal("er.doc", "provider", panel=set())
    assert store.authorised_read(er, "Patient", "pat-1000001", break_glass=True,
                                 reason="unresponsive patient in ED")
    uses = store.break_glass_uses()
    assert len(uses) == 1
    assert uses[0][1] == "er.doc"
    assert "unresponsive" in uses[0][-1]


def test_break_the_glass_does_not_promote_an_admin(world):
    """Emergency access is a CLINICAL override. If it let admins through it
    would be a documented backdoor rather than a safety valve."""
    store, who = world
    with pytest.raises(AccessDenied):
        store.authorised_read(who["admin"], "Observation", "obs-MSG00008-0",
                              break_glass=True, reason="ticket 4471")


# ---------------------------------------------------------------------------
# A40 patient merge -- the hardest ADT message
# ---------------------------------------------------------------------------
import merge as MG


def test_a40_parses_survivor_from_pid_and_loser_from_mrg():
    """Getting these the wrong way round merges the wrong direction and is
    undetectable from the data afterwards."""
    survivor, merged = MG.parse_a40(hl7v2.parse(feed.GOLDEN["A40_merge"]))
    assert survivor == "1000001"          # PID-3
    assert merged == "3000003"            # MRG-1


def test_a40_refuses_to_merge_a_patient_into_itself():
    bad = feed._msg(
        r"MSH|^~\&|E|H|I|R|20240710090000||ADT^A40|MSGX|P|2.5.1",
        r"PID|1||1000001^^^MAIN_HOSP^MR||A^B||19560312|F",
        r"MRG|1000001^^^MAIN_HOSP^MR",
    )
    with pytest.raises(MG.MergeError):
        MG.parse_a40(hl7v2.parse(bad))


def test_merge_repoints_clinical_resources_and_deletes_nothing(ingested):
    """The loser's observations must now belong to the survivor, and the
    loser's own record must still exist -- merges are sometimes wrong."""
    store = ingested.store
    assert ingested.stats["merges"] == 2
    loser = store.get_raw("Patient", "pat-3000003")
    assert loser is not None, "the merged patient must not be deleted"
    assert loser["active"] is False
    orphans = store.con.execute(
        "SELECT COUNT(*) FROM resource WHERE patient_id='pat-3000003' "
        "AND resource_type != 'Patient'").fetchone()[0]
    assert orphans == 0, "clinical resources must have moved to the survivor"


def test_merge_writes_reciprocal_fhir_links(ingested):
    store = ingested.store
    loser = store.get_raw("Patient", "pat-3000003")
    survivor = store.get_raw("Patient", "pat-1000001")
    assert any(l["type"] == "replaced-by" for l in loser["link"])
    assert any(l["type"] == "replaces"
               and l["other"]["reference"].endswith("pat-3000003")
               for l in survivor["link"])


def test_retired_identifiers_stay_queryable_on_the_survivor(ingested):
    """Outside systems keep sending the old MRN for years. Dropping it means
    every one of those messages fails to match."""
    survivor = ingested.store.get_raw("Patient", "pat-1000001")
    values = {i["value"] for i in survivor["identifier"]}
    assert {"1000001", "3000003"} <= values
    assert any(i.get("use") == "old" for i in survivor["identifier"])


def test_merge_chains_resolve_to_the_end(ingested):
    """A merged into B, then B into C. A query for A must find C. A system
    that follows one hop returns a patient that no longer exists."""
    store = ingested.store
    assert MG.resolve(store, "pat-4000004") == "pat-1000001"
    assert MG.resolve(store, "pat-3000003") == "pat-1000001"
    assert MG.resolve(store, "pat-1000001") == "pat-1000001"


def test_merge_is_idempotent(ingested):
    """Feeds get replayed. Applying the same merge twice must not move data
    twice or corrupt the link graph."""
    store = ingested.store
    before_links = len(store.get_raw("Patient", "pat-1000001")["link"])
    again = MG.apply_merge(store, "1000001", "3000003")
    assert again["already_applied"] is True
    assert again["moved"] == 0
    assert len(store.get_raw("Patient", "pat-1000001")["link"]) == before_links


def test_merge_cycles_raise_rather_than_loop(ingested):
    """A cycle is always a data error. Silently breaking out would return an
    arbitrary member of the cycle, which is worse than failing."""
    store = ingested.store
    MG.ensure_schema(store)
    store.con.execute(
        "INSERT INTO patient_merge VALUES (?,?,?,?,?,?,?)",
        ("cyc", None, "pat-4000004", "pat-1000001", 0.0, "[]", "applied"))
    store.con.commit()
    with pytest.raises(MG.MergeCycle):
        MG.resolve(store, "pat-4000004")


def test_unmerge_restores_the_previous_state(ingested):
    """A merge that cannot be undone is a one-way door on a decision that is
    sometimes wrong -- and a wrong merge puts one person's allergies on
    another person's chart."""
    store = ingested.store
    merge_id = ingested.merges[0]["merge_id"]
    moved_before = store.con.execute(
        "SELECT COUNT(*) FROM resource WHERE patient_id='pat-1000001'"
    ).fetchone()[0]

    res = MG.unmerge(store, merge_id)
    assert res["already_reversed"] is False
    assert res["restored"] >= 1

    loser = store.get_raw("Patient", "pat-3000003")
    assert loser["active"] is True
    assert not any(l["type"] == "replaced-by" for l in loser.get("link", []))
    survivor = store.get_raw("Patient", "pat-1000001")
    assert not any(l.get("other", {}).get("reference", "").endswith("pat-3000003")
                   for l in survivor.get("link", []))
    after = store.con.execute(
        "SELECT COUNT(*) FROM resource WHERE patient_id='pat-1000001'"
    ).fetchone()[0]
    assert after < moved_before, "resources should have moved back"


def test_unmerge_is_itself_idempotent(ingested):
    store = ingested.store
    merge_id = ingested.merges[0]["merge_id"]
    MG.unmerge(store, merge_id)
    second = MG.unmerge(store, merge_id)
    assert second["already_reversed"] is True


def test_merge_history_is_recorded(ingested):
    rows = MG.merge_history(ingested.store, "pat-1000001")
    assert len(rows) >= 1
    assert all(r[4] in ("applied", "reversed") for r in rows)
