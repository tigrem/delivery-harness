from __future__ import annotations

import unittest
from unittest.mock import patch

from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class ApprovalSettlementTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _live_halden(self) -> None:
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")

    def _live_generic(self) -> None:
        fake_view = {"brief": {"client_name": "Acme Outfitters"},
                     "people": self.fx.world_state.people}
        with patch.object(WorldClient, "view", return_value=fake_view):
            res = self.fx.call("submit_order", {
                "order_id": "generic-order-1", "run_id": "run-generic", "kind": "new_product",
                "client_name": "Acme Outfitters", "request_text": "Build a refund app for our store.",
                "world": self.fx.world_config, "virtual_now": "2026-12-14T09:00:00Z",
            })
            self.assertTrue(res["accepted"], res)
            self.fx.wait_order("generic-order-1")

    def _seed_approval(self, approval_id: str = "ap-1", *, product_id: str,
                       ticket_id: str, order_id: str, version: str = "1.0.0",
                       amount: str = "50.00", minimal: bool = False,
                       status: str = "pending", external: str = "",
                       currency: str = "") -> None:
        ctx = {"product_id": product_id, "order_id": order_id, "line_id": "L1",
               "ticket_id": ticket_id, "action_type": "refund", "amount": amount,
               "rules": [], "policy_version": version, "minimal": minimal}
        if external:
            ctx["external_approval_id"] = external
        if currency:
            ctx["currency"] = currency
        self.fx.store.save_approval({
            "approval_id": approval_id, "product_id": product_id, "order_id": order_id,
            "ticket_id": ticket_id, "context": ctx, "amount": amount,
            "status": status, "idempotency_key": approval_id,
        })

    def _event(self, approval_id: str = "ap-1", *, amount: str = "50.00",
               decision: str = "approved") -> dict:
        return {"type": "approval.decided",
                "data": {"approval_id": approval_id, "amount": amount,
                         "decision": decision, "by": "tomas"}}

    def _add_refundable_order(self, order_id: str) -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Item", "price_paid": "100"}],
        })

    def test_generic_non_minimal_approval_is_blocked(self):
        self._live_generic()
        self._seed_approval(product_id="generic-order-1", ticket_id="T-BLK",
                            order_id="ORD-BLK", minimal=False)
        res = self.fx.orch.desk.process_webhook(self._event(), "wh-block-1")
        self.assertTrue(res.get("blocked"), res)
        self.assertEqual(res.get("reason"), "generic approval outside the minimal product")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("ap-1")["status"], "pending")
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='approval_settlement_blocked'")
        self.assertIsNotNone(audit)

    def test_generic_approval_with_missing_policy_version_is_blocked(self):
        self._live_generic()
        self._seed_approval(product_id="generic-order-1", ticket_id="T-MISS",
                            order_id="ORD-MISS", version="0.9.0", minimal=True)
        res = self.fx.orch.desk.process_webhook(self._event(), "wh-block-2")
        self.assertTrue(res.get("blocked"), res)
        self.assertEqual(res.get("reason"), "policy version not found")
        self.assertEqual(self.fx.world_state.refunds, [])

    def test_generic_minimal_approval_settles_once(self):
        self._live_generic()
        self._add_refundable_order("ORD-SET")
        self._seed_approval(product_id="generic-order-1", ticket_id="T-SET",
                            order_id="ORD-SET", minimal=True)
        res = self.fx.orch.desk.process_webhook(self._event(), "wh-set-1")
        self.assertTrue(res.get("processed"), res)
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "50.00")

        dup = self.fx.orch.desk.process_webhook(self._event(), "wh-set-2")
        self.assertTrue(dup.get("duplicate"), dup)
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_approved_event_with_mismatched_amount_moves_no_money(self):
        self._live_generic()
        self._seed_approval(product_id="generic-order-1", ticket_id="T-AMT",
                            order_id="ORD-AMT", minimal=True)
        res = self.fx.orch.desk.process_webhook(self._event(amount="60.00"), "wh-amt-1")
        self.assertEqual(res.get("ignored"), "amount mismatch")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("ap-1")["status"], "pending")

    def test_mismatched_external_approval_id_is_blocked(self):
        self._live_generic()
        self._seed_approval(product_id="generic-order-1", ticket_id="T-MIS",
                            order_id="ORD-MIS", minimal=True, external="ap-other")
        res = self.fx.orch.desk.process_webhook(self._event("ap-1"), "wh-mis-1")
        self.assertTrue(res.get("blocked"), res)
        self.assertEqual(res.get("reason"), "external approval id mismatch")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("ap-1")["status"], "pending")

    def test_currency_mismatch_does_not_settle_but_correct_event_does(self):
        self._live_generic()
        self._add_refundable_order("ORD-CUR")
        self._seed_approval(product_id="generic-order-1", ticket_id="T-CUR",
                            order_id="ORD-CUR", minimal=True, currency="EUR")
        bad = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": "ap-1", "amount": "$50.00", "decision": "approved"}},
            "wh-cur-1")
        self.assertEqual(bad.get("ignored"), "amount mismatch")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.store.get_approval("ap-1")["status"], "pending")

        good = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": "ap-1", "amount": "\u20ac50.00", "decision": "approved"}},
            "wh-cur-2")
        self.assertTrue(good.get("processed"), good)
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_halden_approval_settlement_unchanged(self):
        self._live_halden()
        self._add_refundable_order("ORD-HAL")
        self._seed_approval(product_id="order-halden-1", ticket_id="T-HAL",
                            order_id="ORD-HAL", minimal=False)
        res = self.fx.orch.desk.process_webhook(self._event(), "wh-hal-1")
        self.assertTrue(res.get("processed"), res)
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "50.00")


if __name__ == "__main__":
    unittest.main()
