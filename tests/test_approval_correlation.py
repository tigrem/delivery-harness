from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from halden_harness.desk import (
    RefundDesk, _approval_subject_hints, _extract_approval_id,
)
from halden_harness.store import Store

from .fixture import HarnessFixture

# Exactly the wording recorded in data/next-run (run 01a27e16): the local
# context was written after the change re-request, the event subject was the
# first request's wording. Both describe ticket TK-102 / order HO-102 / line L1
# and $412.00.
RECORDED_LOCAL_SUMMARY = (
    "Approval requested under R10 (limit $150.00): refund of $412.00 for ticket TK-102, "
    "order HO-102, line L1 under R1 and R5. Within the 45-day full-refund window under R1."
)
RECORDED_EVENT_SUBJECT = (
    "Approval requested under R10 (limit $250.00): refund of $412.00 for ticket TK-102, "
    "order HO-102, line L1 under R1 and R5. Within the 30-day full-refund window under R1."
)


class ApprovalCorrelationUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "harness.sqlite3")
        self.desk = RefundDesk(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def _approval(self, approval_id: str, *, summary: str, amount: str = "412.00",
                  status: str = "pending", ticket_id: str = "TK-102",
                  order_id: str = "HO-102", line_id: str | None = "L1",
                  action_type: str = "refund") -> None:
        context = {"summary_text": summary, "amount": amount, "ticket_id": ticket_id,
                   "order_id": order_id, "action_type": action_type,
                   "policy_version": "1.1.0"}
        if line_id is not None:
            context["line_id"] = line_id
        self.store.save_approval({
            "approval_id": approval_id, "product_id": "p", "order_id": order_id,
            "ticket_id": ticket_id, "context": context,
            "amount": amount, "status": status, "idempotency_key": approval_id,
        })

    def test_external_id_from_the_world_response_shape(self):
        # Shape returned by the mock world and the strict contract-check world.
        self.assertEqual(_extract_approval_id({"approval_id": "ap_1", "status": "pending"}), "ap_1")
        self.assertEqual(
            _extract_approval_id({"ok": True, "data": {"approval_id": "ap_2", "status": "pending"}}),
            "ap_2",
        )

    def test_subject_hints_read_identifiers(self):
        hints = _approval_subject_hints(RECORDED_EVENT_SUBJECT)
        self.assertEqual(hints["ticket_id"], "TK-102")
        self.assertEqual(hints["order_id"], "HO-102")
        self.assertEqual(hints["line_id"], "L1")

    def test_subject_hints_ignore_prose_words(self):
        self.assertEqual(
            _approval_subject_hints("Approval requested in order to refund the line item"),
            {},
        )

    def test_recorded_subject_drift_correlates_by_identity_and_amount(self):
        self._approval("local-a", summary=RECORDED_LOCAL_SUMMARY)
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": RECORDED_EVENT_SUBJECT, "amount": 41200})
        self.assertIsNotNone(row)
        self.assertEqual(row["approval_id"], "local-a")
        self.assertEqual(why, "")

    def test_complete_identity_candidate_correlates(self):
        self._approval("local-a", summary="different wording")
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": RECORDED_EVENT_SUBJECT, "amount": 41200})
        self.assertIsNotNone(row)
        self.assertEqual(row["approval_id"], "local-a")
        self.assertEqual(why, "")

    def test_candidate_missing_an_event_identifier_is_rejected(self):
        # Event names ticket, order and line; the candidate has no line id.
        self._approval("local-a", summary="different wording", line_id=None)
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": RECORDED_EVENT_SUBJECT, "amount": 41200})
        self.assertIsNone(row)
        self.assertEqual(why, "no matching summary/amount")

    def test_conflicting_line_hint_does_not_correlate(self):
        self._approval("local-a", summary="different wording", line_id="L2")
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": RECORDED_EVENT_SUBJECT, "amount": 41200})
        self.assertIsNone(row)
        self.assertEqual(why, "no matching summary/amount")

    def test_ambiguous_complete_candidates_are_rejected(self):
        self._approval("local-1", summary="wording one")
        self._approval("local-2", summary="wording two")
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": RECORDED_EVENT_SUBJECT, "amount": 41200})
        self.assertIsNone(row)
        self.assertEqual(why, "ambiguous")

    def test_terminal_approval_does_not_shadow_pending_match(self):
        self._approval("local-old", summary="same summary", amount="99.00", status="processed")
        self._approval("local-new", summary="same summary", amount="99.00", status="pending")
        row, why = self.desk._correlate_approval(
            "ap_9", {"subject": "same summary", "amount": 9900})
        self.assertIsNotNone(row)
        self.assertEqual(row["approval_id"], "local-new")
        self.assertEqual(why, "")

    def test_conflicting_ticket_hint_does_not_correlate(self):
        self._approval("local-a", summary="different wording", ticket_id="TK-A")
        row, why = self.desk._correlate_approval(
            "ap_1",
            {"subject": "Approval for ticket TK-B, order HO-102, line L1",
             "amount": 41200},
        )
        self.assertIsNone(row)
        self.assertEqual(why, "no matching summary/amount")

    def test_action_hint_disambiguates_refund_and_credit(self):
        self._approval("local-refund", summary="wording one", action_type="refund")
        self._approval("local-credit", summary="wording two", action_type="credit")
        subject = "Approval for ticket TK-102, order HO-102, line L1 refund 412.00"
        row, why = self.desk._correlate_approval("ap-1", {"subject": subject, "amount": 41200})
        self.assertIsNotNone(row, why)
        self.assertEqual(row["approval_id"], "local-refund")
        row2, why2 = self.desk._correlate_approval(
            "ap-2", {"subject": subject.replace("refund", "credit"), "amount": 41200})
        self.assertIsNotNone(row2, why2)
        self.assertEqual(row2["approval_id"], "local-credit")
        # Without an action hint the two pending requests are indistinguishable.
        row3, why3 = self.desk._correlate_approval(
            "ap-3", {"subject": "Approval for ticket TK-102, order HO-102, line L1",
                     "amount": 41200})
        self.assertIsNone(row3)
        self.assertEqual(why3, "ambiguous")

    def test_refund_event_never_matches_credit_approval(self):
        self._approval("local-credit", summary="wording", action_type="credit")
        row, why = self.desk._correlate_approval(
            "ap-1", {"subject": "ticket TK-102 order HO-102 line L1 refund 412.00",
                     "amount": 41200})
        self.assertIsNone(row)
        self.assertEqual(why, "no matching summary/amount")

    def test_ambiguous_identity_matches_move_no_money(self):
        self._approval("local-1", summary="wording one", line_id="L1")
        self._approval("local-2", summary="wording two", line_id="L2")
        # The subject names the ticket but not the line, so both rows match.
        row, why = self.desk._correlate_approval(
            "ap_1", {"subject": "Approval for ticket TK-102", "amount": 41200})
        self.assertIsNone(row)
        self.assertEqual(why, "ambiguous")

    def test_unknown_external_id_defers_and_changes_nothing(self):
        res = self.desk.process_webhook(
            {"type": "approval.decided",
             "data": {"approval_id": "ap_missing", "subject": "unknown",
                      "amount": 100, "decision": "approved"}},
            "wh-unknown",
        )
        self.assertTrue(res.get("defer"))
        self.assertEqual(self.store.all_approvals(), [])

    def test_duplicate_decision_for_processed_approval_is_ignored(self):
        self.store.save_approval({
            "approval_id": "ap_1", "product_id": "p", "order_id": "o", "ticket_id": "t",
            "context": {}, "amount": "412.00", "status": "processed", "idempotency_key": "k",
        })
        res = self.desk.process_webhook(
            {"type": "approval.decided",
             "data": {"approval_id": "ap_1", "decision": "approved"}},
            "wh-dup",
        )
        self.assertTrue(res.get("duplicate"))


class ApprovalCorrelationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-APR", "customer_email": "apr@example.com", "gift": False,
            "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Two-person tent", "price_paid": "420"}],
        })
        self.fx.add_ticket("T-APR", "apr@example.com", "ORD-APR", "Unused tent, refund please.",
                           order_number="ORD-APR")

    def tearDown(self):
        self.fx.stop()

    def _event(self, approval_id: str, decision: str = "approved") -> dict:
        return {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                "data": {"approval_id": approval_id, "subject": "ticket", "amount": 41200,
                         "decision": decision, "by": "tomas"}}

    def test_external_id_is_persisted_and_decision_applies_once(self):
        res = self.fx.deliver_ticket("req-apr", "T-APR")
        self.assertEqual(res["status"], "deferred")
        aid = self.fx.world_state.approval_requests[0]["approval_id"]
        self.assertEqual(aid, "ap_1")

        row = self.fx.store.get_approval(aid)
        self.assertIsNotNone(row)
        ctx = json.loads(row["context_json"])
        self.assertEqual(ctx["external_approval_id"], aid)
        self.assertEqual(ctx["amount_minor"], 41200)
        self.assertEqual(self.fx.store.find_approval_by_external_id(aid)["approval_id"], aid)

        ev = self._event(aid)
        mid = self.fx.relay_state.enqueue_webhook(ev, webhook_id="wh-apr-1")
        self.fx.pump_reply(mid)
        self.fx.wait_until(lambda: len(self.fx.world_state.refunds) == 1, message="refund not issued")
        self.fx.wait_until(lambda: self.fx.store.get_approval(aid)["status"] == "processed")
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "412.00")

        # A repeated decision under a new webhook id changes nothing.
        dup = self.fx.orch.desk.process_webhook(ev, "wh-apr-dup")
        self.assertTrue(dup.get("duplicate"))
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_unknown_approval_id_is_audited_without_money(self):
        self.fx.deliver_ticket("req-apr", "T-APR")
        before = len(self.fx.world_state.refunds)
        res = self.fx.orch.desk.process_webhook(self._event("ap_nope"), "wh-apr-missing")
        self.assertTrue(res.get("defer"))
        self.assertEqual(len(self.fx.world_state.refunds), before)
        self.assertIsNone(self.fx.store.get_approval("ap_nope"))
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='approval_event_unknown'")
        self.assertIsNotNone(audit)
        self.assertIn("ap_nope", audit["data_json"])

    def test_partial_identity_candidate_never_moves_money(self):
        # The event names ticket, order and line; this record has no line id.
        self.fx.store.save_approval({
            "approval_id": "local-partial", "product_id": "order-halden-1",
            "order_id": "HO-102", "ticket_id": "TK-102",
            "context": {"summary_text": "different wording", "amount": "412.00",
                        "ticket_id": "TK-102", "order_id": "HO-102",
                        "action_type": "refund", "policy_version": "1.1.0"},
            "amount": "412.00", "status": "pending", "idempotency_key": "local-partial",
        })
        before = len(self.fx.world_state.refunds)
        res = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": "ap_partial",
                     "subject": "Approval for ticket TK-102, order HO-102, line L1",
                     "amount": 41200, "decision": "approved", "by": "tomas"},
        }, "wh-partial")
        self.assertTrue(res.get("defer"), res)
        self.assertEqual(len(self.fx.world_state.refunds), before)
        self.assertEqual(self.fx.store.get_approval("local-partial")["status"], "pending")


if __name__ == "__main__":
    unittest.main()
