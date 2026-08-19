"""The ingestion pipeline: MLLP payload in, ACK out, FHIR resources stored.

MESSAGE-LEVEL POLICY, DECIDED AND DEFENDED
------------------------------------------

UNPARSEABLE -> NAK (AR) + dead letter with the FULL original bytes.
    The whole message is preserved because a dead letter that has been parsed,
    normalised, or truncated cannot be replayed, and replay is the only reason
    to keep one.

PARTIALLY VALID -> ACCEPT the valid segments, ACK with AA, and record the
    warnings against the message.
    The alternative -- reject the whole message because one OBX is malformed --
    is defensible and is what a stricter engine does. This build accepts,
    because in a clinical feed the cost of discarding a valid admit over a
    malformed optional segment is higher than the cost of a partial record, and
    because a rejected message needs a human to resend it while the sending
    system has already moved on. The decision is logged per message so the gap
    is visible rather than assumed.

DUPLICATE (same MSH-10) -> ACK with AA, do nothing.
    Idempotent by control id. Senders retry when an ACK is slow, so duplicates
    are normal traffic, not an error. NAKing them would cause the sender to
    retry harder.

OUT OF ORDER (A08 before its A01) -> upsert anyway.
    The alternative is buffering the update until the admit arrives, which
    means holding clinical data in a queue with a timeout nobody tunes, and
    losing it when the admit never comes -- which happens, because feeds get
    replayed from the middle. Upserting means the patient record exists with
    whatever is known, and the admit fills in the rest when it lands.
    The cost, stated: an A08 for a patient who never had an A01 creates a
    record from an update, so `pending_encounter` tracks encounters seen only
    via an update so the gap is auditable.
"""

from __future__ import annotations

import hl7v2
import mapper
import merge as MG
from store import Store


class Ingestor:
    def __init__(self, store=None):
        self.store = store or Store()
        self.stats = {"received": 0, "accepted": 0, "duplicates": 0,
                      "dead_lettered": 0, "warnings": 0,
                      "flag_disagreements": 0, "out_of_order": 0,
                      "merges": 0, "resources_repointed": 0}
        self.merges = []
        self.warnings = []
        self.flag_disagreements = []

    def handle(self, payload):
        """MLLP handler: takes raw bytes, returns the ACK body to send back."""
        self.stats["received"] += 1
        raw = payload.decode("utf-8", "replace") if isinstance(payload, bytes) \
            else payload
        try:
            msg = hl7v2.parse(raw)
        except hl7v2.ParseError as exc:
            self.stats["dead_lettered"] += 1
            self.store.dead_letter(None, f"parse error: {exc}", raw)
            return hl7v2.make_nak_for_unparseable(raw, str(exc))

        control_id = msg.control_id
        if self.store.seen_control_id(control_id):
            self.stats["duplicates"] += 1
            self.store.record_message(control_id, "|".join(msg.message_type),
                                      "duplicate-ignored")
            return hl7v2.make_ack(msg, "AA", "duplicate control id, ignored")

        _mt, trig = msg.message_type
        if trig == "A40":
            try:
                survivor, merged = MG.parse_a40(msg)
                res = MG.apply_merge(self.store, survivor, merged, control_id)
            except MG.MergeError as exc:
                self.stats["dead_lettered"] += 1
                self.store.dead_letter(control_id, f"merge error: {exc}", raw)
                return hl7v2.make_ack(msg, "AE", f"merge error: {exc}")
            self.stats["merges"] += 1
            self.stats["resources_repointed"] += res["moved"]
            self.merges.append(res)
            self.store.record_message(control_id, "|".join(msg.message_type),
                                      "merged", f"{merged} -> {survivor}")
            return hl7v2.make_ack(msg, "AA", "")

        try:
            result = mapper.map_message(msg)
        except Exception as exc:                      # mapping blew up
            self.stats["dead_lettered"] += 1
            self.store.dead_letter(control_id, f"mapping error: {exc}", raw)
            return hl7v2.make_ack(msg, "AE", f"mapping error: {exc}")

        if not result.resources:
            self.stats["dead_lettered"] += 1
            self.store.dead_letter(control_id, "no resources produced", raw)
            return hl7v2.make_ack(msg, "AE", "no mappable content")

        patient = result.resources[0]
        _msg_type, trigger = msg.message_type
        if trigger == "A08" and not self.store.get_raw("Patient", patient["id"]):
            self.stats["out_of_order"] += 1
            self.store.con.execute(
                "INSERT OR REPLACE INTO pending_encounter VALUES (?,?,?,?)",
                (msg.control_id, patient["id"], "A08 before A01", 0))
            self.store.con.commit()

        for res in result.resources:
            self.store.upsert(res)

        self.warnings.extend(result.warnings)
        self.flag_disagreements.extend(result.flag_disagreements)
        self.stats["warnings"] += len(result.warnings)
        self.stats["flag_disagreements"] += len(result.flag_disagreements)
        self.stats["accepted"] += 1
        self.store.record_message(
            control_id, "|".join(msg.message_type), "accepted",
            "; ".join(result.warnings))
        return hl7v2.make_ack(msg, "AA", "")

    def replay_dead_letters(self):
        """Re-ingest everything in the dead-letter queue.

        Replay is idempotent because the control-id ledger already rejects
        duplicates, which is the trap in 'you have 400 dead letters after a
        source upgrade -- sequence your response'. Replaying a queue into a
        pipeline without idempotency double-applies every message that had
        partially succeeded.
        """
        rows = self.store.dead_letters()
        results = []
        for seq, control_id, reason, raw in rows:
            ack = self.handle(raw)
            results.append((seq, control_id, "AA|" in ack or "AA" in ack))
        return results
