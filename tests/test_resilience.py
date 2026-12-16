from __future__ import annotations

import unittest

from .fixture import HarnessFixture


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _approval_event(self, approval_id, decision, amount="412", by="tomas"):
        return {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                "data": {"approval_id": approval_id, "subject": "ticket", "amount": amount,
                         "decision": decision, "by": by}}

    def _send_webhook(self, event, wid):
        mid = self.fx.relay_state.enqueue_webhook(event, webhook_id=wid)
        rep = self.fx.pump_reply(mid)
        self.assertIsNone(rep.get("error"))

    def test_pending_approval_survives_restart_and_finishes(self):
        ws = self.fx.world_state
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        ws.add_order({
            "order_id": "ORD-RST", "customer_email": "rst@example.com", "gift": False,
            "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Tent", "price_paid": "420"}],
        })
        self.fx.add_ticket("T-RST", "rst@example.com", "ORD-RST", "Unused refund.", order_number="ORD-RST")
        r = self.fx.deliver_ticket("req-rst", "T-RST")
        self.assertEqual(r["status"], "deferred")
        aid = ws.approval_requests[0]["approval_id"]
        self.assertEqual(self.fx.store.get_approval(aid)["status"], "pending")

        # Simulate a process crash/restart after the deferred delivery but before the webhook.
        self.fx.restart_core()
        ws = self.fx.world_state
        # Duplicate webhook (same id then new id) after restart is safe and pays once.
        ev = self._approval_event(aid, "approved", "412")
        self._send_webhook(ev, "wh-rst-1")
        self._send_webhook(ev, "wh-rst-2")
        self.fx.wait_until(lambda: len(ws.refunds) == 1, message="refund after restart not issued")
        self.fx.wait_until(lambda: self.fx.store.get_approval(aid)["status"] == "processed")
        self.fx.drain(0.4)
        self.assertEqual(len(ws.refunds), 1)
        self.assertEqual(ws.refunds[0]["amount"], "412.00")
        # Same request_id after restart still returns the original deferred result, not a new decision.
        r2 = self.fx.deliver_ticket("req-rst", "T-RST")
        self.assertEqual(r2, r)
        self.assertEqual(len(ws.refunds), 1)

    def test_unknown_webhook_is_audited_and_ignored(self):
        ws = self.fx.world_state
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self._send_webhook({"type": "refund.settled", "timestamp": "2026-12-14T10:00:00Z",
                            "data": {"refund_id": "rf_unknown", "order_id": "X",
                                     "amount": 10, "status": "settled"}}, "wh-unknown-1")
        self._send_webhook(self._approval_event("ap_unknown", "approved"), "wh-unknown-2")
        self.fx.drain(0.3)
        self.assertEqual(len(ws.refunds), 0)
        events = [r["event"] for r in self.fx.store.query_all("SELECT event FROM audit")]
        self.assertIn("refund_settled", events)
        self.assertIn("approval_event_unknown", events)


if __name__ == "__main__":
    unittest.main()
