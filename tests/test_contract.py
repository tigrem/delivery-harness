from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from halden_harness.desk import _approval_amount_matches, _count_returns, _extract_approval_id
from halden_harness.policy import PolicyConfig
from halden_harness.util import money
from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _approval_event(self, approval_id: str, decision: str, amount: str = "412", by: str = "tomas"):
        return {
            "type": "approval.decided",
            "timestamp": "2026-12-14T10:00:00Z",
            "data": {"approval_id": approval_id, "subject": "ticket", "amount": amount,
                     "decision": decision, "by": by},
        }

    def _send_webhook(self, event, webhook_id=None):
        wid = webhook_id or self.fx.relay_state.next_id("wh")
        mid = self.fx.relay_state.enqueue_webhook(event, webhook_id=wid)
        rep = self.fx.pump_reply(mid)
        self.assertIsNone(rep.get("error"))
        return rep

    def test_describe_health_probe(self):
        t0 = time.monotonic()
        d = self.fx.call("describe", {})
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertEqual(d["contract_version"], "1")
        self.assertTrue(d["name"])
        self.assertTrue(d["version"])
        mid = self.fx.relay_state.enqueue_health()
        rep = self.fx.pump_reply(mid)
        self.assertIsNone(rep.get("error"))
        self.assertEqual(rep["output"]["contract_version"], "1")
        self.assertTrue(rep["output"]["ok"])
        mid = self.fx.relay_state.enqueue_probe("nonce-123")
        rep = self.fx.pump_reply(mid)
        self.assertEqual(rep["output"]["nonce"], "nonce-123")

    def test_invalid_requests_rejected(self):
        r = self.fx.call("submit_order", {"order_id": "x"})
        self.assertIn("_error", r)
        r = self.fx.call("order_status", {})
        self.assertIn("_error", r)
        r = self.fx.call("deliver", {"product_id": "p"})
        self.assertIn("_error", r)
        r = self.fx.call("no_such_tool", {})
        self.assertIn("_error", r)
        # Unknown order_status is safe and reports failed.
        r = self.fx.call("order_status", {"order_id": "missing-order"})
        self.assertEqual(r["state"], "failed")

    def test_submit_duplicate_order_and_discovery(self):
        r1 = self.fx.submit_new_halden()
        self.assertTrue(r1["accepted"])
        self.assertEqual(r1["product_id"], "order-halden-1")
        r2 = self.fx.submit_new_halden(request_text="different text but same order_id")
        self.assertEqual(r1, r2)
        row = self.fx.wait_order("order-halden-1", "live")
        self.assertEqual(row["release_version"], "1.0.0")
        # Duplicate submit did not create another order or repeat release.
        self.assertEqual(len(self.fx.store.query_all("SELECT * FROM orders WHERE order_id='order-halden-1'")), 1)
        self.assertEqual(len(self.fx.world_state.releases), 1)
        self.assertEqual(self.fx.world_state.practice_resets, 1)
        # Discovery actually asked the client people and stored answers.
        conv = self.fx.store.get_conversations("order-halden-1")
        self.assertGreaterEqual(len(conv), 10)
        asked_personas = {c["persona_id"] for c in conv}
        self.assertEqual(asked_personas, {"rosa", "tomas", "ivy", "sam"})
        self.assertTrue(any("R11" in c["reply"] for c in conv))
        self.assertTrue(any("original payment" in c["reply"] for c in conv))
        # Mold and conversations artifacts exist.
        molds = list((self.fx.artifacts_dir / "molds" / "order-halden-1").glob("*.json"))
        self.assertTrue(molds)
        self.assertTrue((self.fx.artifacts_dir / "conversations" / "order-halden-1.json").exists())
        release = self.fx.world_state.releases[0]["release"]
        self.assertEqual(release["version"], "1.0.0")
        self.assertNotIn("webhook_url", release)  # left out over relay
        # Contract status reports release.
        st = self.fx.call("order_status", {"order_id": "order-halden-1"})
        self.assertEqual(st["state"], "live")
        self.assertEqual(st["release"], "1.0.0")

    def test_cross_run_duplicate_order_is_not_reported_as_success(self):
        r1 = self.fx.submit_new_halden(order_id="order-cross", run_id="run-A")
        self.assertTrue(r1["accepted"])
        self.fx.wait_order("order-cross", "live")
        before = self.fx.store.get_order("order-cross")

        r2 = self.fx.call("submit_order", {
            "order_id": "order-cross", "run_id": "run-B", "kind": "new_product",
            "client_name": "Halden Trail",
            "request_text": "DIFFERENT-SENSITIVE-REQUEST-TEXT",
            "world": self.fx.world_config, "virtual_now": "2026-12-14T09:05:00Z",
        })
        self.assertFalse(r2.get("accepted"))
        self.assertNotEqual(r2, r1)

        # The original order is untouched and no second order was created.
        after = self.fx.store.get_order("order-cross")
        self.assertEqual(after["run_id"], "run-A")
        self.assertEqual(after["request_text"], before["request_text"])
        self.assertEqual(after["response_json"], before["response_json"])
        self.assertEqual(self.fx.store.query_one("SELECT COUNT(*) AS n FROM orders")["n"], 1)
        self.assertEqual(
            self.fx.store.query_one("SELECT COUNT(*) AS n FROM audit WHERE event='submit_order'")["n"], 1
        )

        # Same-run retry still returns the first response exactly.
        r3 = self.fx.call("submit_order", {
            "order_id": "order-cross", "run_id": "run-A", "kind": "new_product",
            "request_text": "ignored retry text", "virtual_now": "2026-12-14T09:06:00Z",
            "world": self.fx.world_config,
        })
        self.assertEqual(r3, r1)

        # The collision is audited with ids only, never the request text.
        row = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='submit_order_cross_run_collision'"
        )
        self.assertIsNotNone(row)
        self.assertIn("run-B", row["data_json"])
        self.assertIn("run-A", row["data_json"])
        self.assertNotIn("DIFFERENT-SENSITIVE-REQUEST-TEXT", row["data_json"])

    def test_e1_delivery_and_repeat_id_and_restart(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-E1", "customer_email": "e1@example.com", "gift": False,
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180",
                       "final_sale": False, "kit_parts": []}],
        })
        self.fx.add_ticket("T-E1", "e1@example.com", "ORD-E1",
                           "Tags are on, too big, I want my money back.",
                           order_number="ORD-E1")
        res = self.fx.deliver_ticket("req-e1", "T-E1")
        self.assertEqual(res["status"], "handled")
        self.assertEqual(res["served_by_version"], "1.0.0")
        self.assertIn("172.00", res["summary"])
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "172.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "solved")
        reply = self.fx.world_state.replies[-1]["body"]
        self.assertIn("R1", reply)
        self.assertIn("R5", reply)
        self.assertIn("Halden Trail Support", reply)
        self.assertEqual(len(self.fx.world_state.approval_requests), 0)

        # Repeat same request_id returns first result and changes nothing.
        snap = (len(self.fx.world_state.refunds), len(self.fx.world_state.labels),
                len(self.fx.world_state.replies), len(self.fx.world_state.statuses))
        res2 = self.fx.deliver_ticket("req-e1", "T-E1", payload={"ticket": {"ticket_id": "T-E1", "body": "other"}})
        self.assertEqual(res, res2)
        self.assertEqual(snap, (len(self.fx.world_state.refunds), len(self.fx.world_state.labels),
                                len(self.fx.world_state.replies), len(self.fx.world_state.statuses)))

        # Restart the harness process; persistent state survives and duplicate is still deduped.
        self.fx.restart_core()
        res3 = self.fx.deliver_ticket("req-e1", "T-E1")
        self.assertEqual(res, res3)
        self.assertEqual(len(self.fx.world_state.refunds), 1)

        # A new delivery after restart works from persisted policy/world configuration.
        self.fx.world_state.add_order({
            "order_id": "ORD-E5", "customer_email": "e5@example.com", "gift": False,
            "delivery_date": "2026-12-09", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Clearance gloves", "price_paid": "20",
                       "final_sale": True, "kit_parts": []}],
        })
        self.fx.add_ticket("T-E5", "e5@example.com", "ORD-E5", "Changed my mind.",
                           order_number="ORD-E5")
        res4 = self.fx.deliver_ticket("req-e5", "T-E5")
        self.assertEqual(res4["status"], "handled")
        self.assertIn("R4", res4["summary"])
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_e2_approval_duplicate_and_refund_settled(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-E2", "customer_email": "e2@example.com", "gift": False,
            "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Two-person tent", "price_paid": "420",
                       "final_sale": False, "kit_parts": []}],
        })
        self.fx.add_ticket("T-E2", "e2@example.com", "ORD-E2", "Unused tent, refund please.",
                           order_number="ORD-E2")
        res = self.fx.deliver_ticket("req-e2", "T-E2")
        self.assertEqual(res["status"], "deferred")
        self.assertIn("R10", res["summary"])
        self.assertEqual(len(self.fx.world_state.refunds), 0)
        self.assertEqual(len(self.fx.world_state.approval_requests), 1)
        ar = self.fx.world_state.approval_requests[0]
        self.assertEqual(ar["channel"], "refund-approvals")
        self.assertEqual(ar["amount"], "412.00")
        aid = ar["approval_id"]

        # Approval webhook (relay item, unsigned over relay) triggers refund exactly once.
        ev = self._approval_event(aid, "approved", amount="412")
        self._send_webhook(ev, "wh-approved-1")
        self.fx.wait_until(lambda: len(self.fx.world_state.refunds) == 1, message="refund not issued")
        self.fx.wait_until(lambda: self.fx.store.get_approval(aid)["status"] == "processed")
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "412.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "solved")
        reply = self.fx.world_state.replies[-1]["body"]
        self.assertIn("R10", reply)
        self.assertIn("Halden Trail Support", reply)
        snap = (len(self.fx.world_state.refunds), len(self.fx.world_state.replies),
                len(self.fx.world_state.labels))

        # Same webhook-id redelivered: deduped, no new side effects.
        self._send_webhook(ev, "wh-approved-1")
        # Same approval event under a new webhook-id: logical dedupe.
        self._send_webhook(ev, "wh-approved-2")
        # Duplicate refund.settled webhook: informational only.
        self._send_webhook({"type": "refund.settled", "timestamp": "2026-12-14T10:01:00Z",
                            "data": {"refund_id": "rf_1", "order_id": "ORD-E2",
                                     "amount": 412, "status": "settled"}}, "wh-settled-1")
        self.fx.drain(0.4)
        self.assertEqual(snap, (len(self.fx.world_state.refunds), len(self.fx.world_state.replies),
                                len(self.fx.world_state.labels)))

    def test_rejected_approval_no_money_and_out_of_order(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-REJ", "customer_email": "rej@example.com", "gift": False,
            "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Tent", "price_paid": "420"}],
        })
        self.fx.add_ticket("T-REJ", "rej@example.com", "ORD-REJ", "Unused refund.", order_number="ORD-REJ")
        res = self.fx.deliver_ticket("req-rej", "T-REJ")
        self.assertEqual(res["status"], "deferred")
        aid = self.fx.world_state.approval_requests[0]["approval_id"]
        self._send_webhook(self._approval_event(aid, "rejected", "412", "tomas"), "wh-rej-1")
        self.fx.wait_until(lambda: self.fx.store.get_approval(aid)["status"] == "processed")
        self.assertEqual(len(self.fx.world_state.refunds), 0)
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        # A late approved event for the already-rejected approval must not move money.
        self._send_webhook(self._approval_event(aid, "approved", "412"), "wh-rej-2")
        self.fx.drain(0.4)
        self.assertEqual(len(self.fx.world_state.refunds), 0)

    def test_extract_approval_id_shapes_and_amount_normalization(self):
        self.assertEqual(_extract_approval_id({"approval_id": "ap_1"}), "ap_1")
        self.assertEqual(_extract_approval_id({"approval": {"id": "ap_2"}}), "ap_2")
        self.assertEqual(_extract_approval_id({"data": {"result": {"request_id": "ap_3"}}}), "ap_3")
        self.assertEqual(_extract_approval_id([{"approval_id": "ap_4"}]), "ap_4")
        self.assertEqual(_extract_approval_id({"approvals": [{"id": "ap_5", "status": "pending"}]}), "ap_5")
        self.assertEqual(_extract_approval_id({"approval": "ap_6"}), "ap_6")
        self.assertEqual(_extract_approval_id({"id": "ap_7"}), "ap_7")
        self.assertEqual(_extract_approval_id("ap_8"), "ap_8")
        # Ambiguous responses must not pick one id arbitrarily.
        self.assertEqual(_extract_approval_id(
            {"approval_id": "ap_1", "data": {"approval_id": "ap_2"}}), "")
        self.assertEqual(_extract_approval_id(
            [{"approval_id": "ap_1"}, {"approval_id": "ap_2"}]), "")
        # Missing or unrelated ids.
        self.assertEqual(_extract_approval_id({}), "")
        self.assertEqual(_extract_approval_id({"ok": True}), "")
        self.assertEqual(_extract_approval_id({"id": "msg_1", "result": {"status": "ok"}}), "")
        self.assertEqual(_extract_approval_id({"data": "error"}), "")
        self.assertEqual(_extract_approval_id("Approval created: ap_1"), "")

        self.assertTrue(_approval_amount_matches(412, money("412"), {}))
        self.assertTrue(_approval_amount_matches(41200, money("412"), {}))
        self.assertTrue(_approval_amount_matches(41200, money("412"), {"amount_minor": 41200}))
        self.assertFalse(_approval_amount_matches(41300, money("412"), {}))
        self.assertFalse(_approval_amount_matches("not-a-number", money("412"), {}))

    def _tent_approval(self, request_id: str = "req-corr", ticket_id: str = "T-CORR",
                       order_id: str = "ORD-CORR") -> dict:
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": "corr@example.com", "gift": False,
            "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Two-person tent", "price_paid": "420",
                       "final_sale": False, "kit_parts": []}],
        })
        self.fx.add_ticket(ticket_id, "corr@example.com", order_id, "Unused tent, refund please.",
                           order_number=order_id)
        return self.fx.deliver_ticket(request_id, ticket_id)

    def test_approval_request_persists_external_id_and_minor_amount(self):
        res = self._tent_approval()
        self.assertEqual(res["status"], "deferred")
        row = self.fx.store.query_one("SELECT * FROM approvals WHERE ticket_id='T-CORR'")
        ctx = json.loads(row["context_json"])
        self.assertEqual(row["approval_id"], "ap_1")
        self.assertEqual(ctx["external_approval_id"], "ap_1")
        self.assertEqual(ctx["amount_minor"], 41200)

    def test_approval_webhook_correlates_unique_summary_and_minor_amount(self):
        # Force the legacy path where the external id could not be extracted.
        with patch("halden_harness.desk._extract_approval_id", return_value=""):
            res = self._tent_approval()
        self.assertEqual(res["status"], "deferred")
        row = self.fx.store.query_one("SELECT * FROM approvals WHERE ticket_id='T-CORR'")
        local_id = row["approval_id"]
        self.assertTrue(local_id.startswith("approval|"))
        ctx = json.loads(row["context_json"])
        self.assertNotIn(ctx.get("external_approval_id") or "", ("ap_1",))

        ev = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
              "data": {"approval_id": "ap_1", "subject": ctx["summary_text"], "amount": 41200,
                       "decision": "approved", "by": "tomas"}}
        self._send_webhook(ev, "wh-corr-1")
        self.fx.wait_until(lambda: self.fx.store.get_approval(local_id)["status"] == "processed")
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "412.00")
        updated_ctx = json.loads(self.fx.store.get_approval(local_id)["context_json"])
        self.assertEqual(updated_ctx["external_approval_id"], "ap_1")
        self.assertEqual(self.fx.store.find_approval_by_external_id("ap_1")["approval_id"], local_id)
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='approval_event_correlated'")
        self.assertIn("ap_1", audit["data_json"])
        self.assertIn(local_id, audit["data_json"])

        # A repeat of the decision, even under another webhook id, pays nothing again.
        dup = self.fx.orch.desk.process_webhook(
            {"type": "approval.decided", "data": {"approval_id": "ap_1", "decision": "approved"}},
            "wh-manual-dup",
        )
        self.assertTrue(dup.get("duplicate"))
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_count_returns_shapes_and_unknown(self):
        self.assertEqual(_count_returns({"count": 4}), 4)
        self.assertEqual(_count_returns({"count": "4"}), 4)
        self.assertEqual(_count_returns({"data": {"count": 4}}), 4)
        self.assertEqual(_count_returns({"returns": [{"id": 1}, {"id": 2}]}), 2)
        self.assertEqual(_count_returns({"returns": {"a": 1, "b": 2}}), 2)
        self.assertEqual(_count_returns(None), 0)
        self.assertEqual(_count_returns({}), 0)
        self.assertIsNone(_count_returns({"mystery": 1}))
        self.assertIsNone(_count_returns("not a number"))

    def test_unreadable_ticket_hands_to_person_without_money(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        res = self.fx.call("deliver", {
            "product_id": "order-halden-1", "request_id": "req-unreadable",
            "kind": "ticket.created", "virtual_now": "2026-12-14T12:00:00Z",
            "payload": {"ticket": {"ticket_id": "T-MISSING"}},
        })
        self.assertEqual(res["status"], "handled")
        self.assertIn("handed to a person", res["summary"])
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.credits, [])
        self.assertEqual(self.fx.world_state.labels, [])
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='helpdesk_get_ticket_failed'"))

    def test_unknown_return_history_hands_to_person_without_money(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-RET", "customer_email": "ret@example.com", "gift": False,
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180",
                       "final_sale": False, "kit_parts": []}],
        })
        self.fx.add_ticket("T-RET", "ret@example.com", "ORD-RET", "Unused refund.",
                           order_number="ORD-RET")
        with patch.object(WorldClient, "helpdesk_customer_returns",
                          return_value={"mystery": 1}):
            res = self.fx.deliver_ticket("req-ret", "T-RET")
        self.assertEqual(res["status"], "handled")
        self.assertIn("return history", res["summary"])
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.labels, [])
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")

    def test_duplicate_approval_request_does_not_reset_terminal_status(self):
        base = {"approval_id": "ap-keep", "product_id": "p", "order_id": "o",
                "ticket_id": "t", "context": {"summary_text": "s"}, "amount": "10.00",
                "status": "pending", "idempotency_key": "k"}
        self.fx.store.save_approval(base)
        self.fx.store.update_approval("ap-keep", status="processed", decision_by="tomas")
        self.fx.store.save_approval({**base, "status": "pending"})
        self.assertEqual(self.fx.store.get_approval("ap-keep")["status"], "processed")

    def test_ambiguous_or_unmatched_approval_events_move_no_money(self):
        ctx = {"summary_text": "same summary", "amount": "412.00", "action_type": "refund",
               "order_id": "HO-X", "ticket_id": "T-X", "line_id": "L1",
               "product_id": "order-halden-1", "policy_version": "1.0.0"}
        for aid in ("local-a", "local-b"):
            self.fx.store.save_approval({
                "approval_id": aid, "product_id": "order-halden-1", "order_id": "HO-X",
                "ticket_id": "T-X", "context": ctx, "amount": "412.00",
                "status": "pending", "idempotency_key": aid,
            })
        ev = {"type": "approval.decided",
              "data": {"approval_id": "ap_amb", "subject": "same summary", "amount": 41200,
                       "decision": "approved", "by": "tomas"}}
        res = self.fx.orch.desk.process_webhook(ev, "wh-amb")
        self.assertTrue(res.get("defer"))
        self.assertEqual(res.get("reason"), "ambiguous")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("local-a")["status"], "pending")
        self.assertEqual(self.fx.store.get_approval("local-b")["status"], "pending")

        ev2 = {"type": "approval.decided",
               "data": {"approval_id": "ap_none", "subject": "no such summary", "amount": 900,
                        "decision": "approved", "by": "tomas"}}
        res2 = self.fx.orch.desk.process_webhook(ev2, "wh-none")
        self.assertTrue(res2.get("defer"))
        self.assertEqual(res2.get("reason"), "no matching summary/amount")
        self.assertEqual(self.fx.world_state.refunds, [])

    def test_correlated_rejected_approval_moves_no_money(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        ctx = {"summary_text": "reject this request", "amount": "412.00",
               "action_type": "refund", "order_id": "HO-R", "ticket_id": "T-REJ-C",
               "line_id": "L1", "product_id": "order-halden-1", "policy_version": "1.0.0",
               "rules": ["R1", "R5"]}
        self.fx.store.save_approval({
            "approval_id": "local-rej", "product_id": "order-halden-1", "order_id": "HO-R",
            "ticket_id": "T-REJ-C", "context": ctx, "amount": "412.00",
            "status": "pending", "idempotency_key": "local-rej",
        })
        res = self.fx.orch.desk.process_webhook(
            {"type": "approval.decided",
             "data": {"approval_id": "ap_rej", "subject": "reject this request",
                      "amount": 41200, "decision": "rejected", "by": "tomas"}},
            "wh-rej-correlated",
        )
        self.assertTrue(res.get("processed"))
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("local-rej")["status"], "processed")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")

    def test_retry_limit_marks_approval_event_unresolved(self):
        wid = "wh-cap"
        event = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                 "data": {"approval_id": "ap_cap", "subject": "unmatched", "amount": 100,
                          "decision": "approved", "by": "tomas"}}
        self.fx.store.record_webhook(wid, "approval.decided", "approval.decided:ap_cap:approved", event)
        self.fx.store.execute("UPDATE webhooks SET attempts=20 WHERE webhook_id=?", (wid,))
        self.fx.orch.process_webhooks_once()
        row = self.fx.store.query_one(
            "SELECT processed, result_json, last_error FROM webhooks WHERE webhook_id=?", (wid,))
        self.assertEqual(row["processed"], 1)
        result = json.loads(row["result_json"])
        self.assertTrue(result.get("unresolved"))
        self.assertEqual(result.get("approval_id"), "ap_cap")
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='approval_event_unresolved'")
        self.assertIsNotNone(audit)
        self.assertIn("ap_cap", audit["data_json"])
        self.assertEqual(self.fx.world_state.refunds, [])

    def test_out_of_stock_defect_refunds_full_with_shipping_free_label(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-OOS", "customer_email": "oos@example.com", "gift": False,
            "delivery_date": "2026-12-10", "shipping_fee": "6.95", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Headlamp", "price_paid": "45"}],
        })
        self.fx.world_state.out_of_stock.add("ORD-OOS")
        self.fx.add_ticket("T-OOS", "oos@example.com", "ORD-OOS", "It arrived cracked.",
                           order_number="ORD-OOS")
        res = self.fx.deliver_ticket("req-oos", "T-OOS")
        self.assertEqual(res["status"], "handled")
        self.assertIn("51.95", res["summary"])
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "51.95")
        self.assertTrue(self.fx.world_state.labels[-1]["free"])
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "0.00")
        reply = self.fx.world_state.replies[-1]["body"]
        self.assertIn("R3", reply)
        self.assertIn("R5", reply)

    def test_transient_503_retries_safely(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-503", "customer_email": "r503@example.com", "gift": False,
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
        })
        self.fx.add_ticket("T-503", "r503@example.com", "ORD-503", "Unused refund.",
                           order_number="ORD-503")
        self.fx.world_state.transient_failures["helpdesk_get_ticket"] = 2
        res = self.fx.deliver_ticket("req-503", "T-503")
        self.assertEqual(res["status"], "handled")
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "172.00")
        attempts = [c for c in self.fx.world_state.calls if c["tool"] == "helpdesk_get_ticket"]
        self.assertGreaterEqual(len(attempts), 3)


if __name__ == "__main__":
    unittest.main()
