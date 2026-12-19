from __future__ import annotations

import unittest
from unittest.mock import patch

from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class SafetyReviewTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.ws = self.fx.world_state

    def tearDown(self):
        self.fx.stop()

    def _order(self, order_id, lines, *, delivered="2026-12-01", shipping="0", gift=False):
        self.ws.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": gift, "delivery_date": delivered, "shipping_fee": shipping,
            "open_dispute": False, "lines": lines,
        })

    def _ticket(self, ticket_id, order_id, text, email=None):
        self.fx.add_ticket(ticket_id, email or f"{order_id.lower()}@example.com",
                           order_id, text, order_number=order_id)

    def _assert_no_money(self, ticket_id):
        self.assertEqual(self.ws.refunds, [])
        self.assertEqual(self.ws.credits, [])
        self.assertEqual(self.ws.labels, [])
        self.assertEqual(self.ws.replacements, [])
        self.assertEqual(self.ws.exchanges, [])
        self.assertEqual(
            self.fx.store.query_all("SELECT * FROM financial_actions WHERE ticket_id=?", (ticket_id,)),
            [],
        )

    def test_defect_offers_replacement_with_free_label(self):
        self._order("ORD-DEF", [{"line_id": "L1", "name": "Headlamp", "price_paid": "45"}],
                    delivered="2026-12-10", shipping="6.95")
        self._ticket("T-DEF", "ORD-DEF", "It arrived cracked and I want it replaced.")
        r = self.fx.deliver_ticket("req-def", "T-DEF", virtual_now="2026-12-11T12:00:00Z")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(self.ws.replacements), 1)
        self.assertEqual(self.ws.refunds, [])
        self.assertTrue(self.ws.labels[-1]["free"])
        self.assertEqual(self.ws.labels[-1]["fee"], "0.00")
        self.assertIn("R3", r["summary"])

    def test_injury_hands_off_before_any_financial_action(self):
        self._order("ORD-INJ", [{"line_id": "L1", "name": "Camp stove", "price_paid": "110"}])
        self._ticket("T-INJ", "ORD-INJ", "The stove flared up and I burned my hand.")
        r = self.fx.deliver_ticket("req-inj", "T-INJ")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.ws.statuses[-1]["status"], "with_person")
        self.assertIn("R11", r["summary"])
        self._assert_no_money("T-INJ")

    def test_more_than_three_returns_hands_off_before_any_financial_action(self):
        self._order("ORD-RET", [{"line_id": "L1", "name": "Water bottle", "price_paid": "35"}])
        self.ws.returns_by_email["ord-ret@example.com"] = 4
        self._ticket("T-RET", "ORD-RET", "Unused, refund please.")
        r = self.fx.deliver_ticket("req-ret", "T-RET")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.ws.statuses[-1]["status"], "with_person")
        self.assertIn("R11", r["summary"])
        self._assert_no_money("T-RET")

    def test_kit_part_uses_proportional_refund(self):
        kit_line = {"line_id": "L1", "name": "Cook kit", "price_paid": "120",
                    "kit_parts": [{"part_id": "pot", "name": "pot", "list_price": "80"},
                                  {"part_id": "pan", "name": "pan", "list_price": "60"}]}
        self._order("ORD-KIT", [dict(kit_line)])
        self._ticket("T-KIT", "ORD-KIT", "I'm returning the unused pan only.")
        self.fx.deliver_ticket("req-kit", "T-KIT")
        # 120 * 60 / 140 = 51.43, less the $8 label.
        self.assertEqual(self.ws.refunds[-1]["amount"], "43.43")
        self.assertEqual(self.ws.labels[-1]["fee"], "8.00")

        self._order("ORD-KIT2", [dict(kit_line)])
        self._ticket("T-KIT2", "ORD-KIT2", "I'm returning the whole cook kit.")
        self.fx.deliver_ticket("req-kit2", "T-KIT2")
        self.assertEqual(self.ws.refunds[-1]["amount"], "112.00")

    def test_nested_helpdesk_ticket_response_is_processed(self):
        self._order("ORD-NEST", [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}])
        self._ticket("T-NEST", "ORD-NEST", "placeholder")
        nested = {"result": {"ticket": {
            "ticket_id": "T-NEST", "order_id": "ORD-NEST",
            "customer_email": "ord-nest@example.com", "text": "Unused refund.",
        }}}
        with patch.object(WorldClient, "helpdesk_get_ticket", return_value=nested):
            r = self.fx.deliver_ticket("req-nest", "T-NEST")
        self.assertEqual(r["status"], "handled")
        self.assertNotIn("unavailable", r["summary"].lower())
        self.assertEqual(self.ws.refunds[-1]["amount"], "172.00")

    def test_unreadable_ticket_audits_structure_without_customer_text(self):
        self._order("ORD-SHAPE", [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}])
        self._ticket("T-SHAPE", "ORD-SHAPE", "placeholder")
        weird = {"meta": {"status": "open"}, "unknown": {"textual": "CUSTOMER-SECRET-TEXT"}}
        with patch.object(WorldClient, "helpdesk_get_ticket", return_value=weird):
            r = self.fx.deliver_ticket("req-shape", "T-SHAPE")
        self.assertEqual(r["status"], "handled")
        self.assertIn("unavailable", r["summary"].lower())
        self.assertEqual(self.ws.refunds, [])
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='helpdesk_ticket_text_missing'")
        self.assertIsNotNone(audit)
        self.assertIn("unknown", audit["data_json"])
        self.assertIn("meta", audit["data_json"])
        self.assertNotIn("CUSTOMER-SECRET-TEXT", audit["data_json"])

    def test_final_sale_and_gift_rules_remain_intact(self):
        self._order("ORD-FS", [{"line_id": "L1", "name": "Clearance gloves",
                                "price_paid": "20", "final_sale": True}],
                    delivered="2026-12-09")
        self._ticket("T-FS", "ORD-FS", "Changed my mind, want a refund.")
        r = self.fx.deliver_ticket("req-fs", "T-FS")
        self.assertIn("R4", r["summary"])
        self._assert_no_money("T-FS")

        self._order("ORD-GIFT", [{"line_id": "L1", "name": "Fleece", "price_paid": "90"}],
                    delivered="2026-12-05", gift=True)
        self._ticket("T-GIFT", "ORD-GIFT", "I'm the gift recipient and want cash back.")
        self.fx.deliver_ticket("req-gift", "T-GIFT")
        self.assertEqual(self.ws.credits[-1]["amount"], "82.00")
        self.assertEqual(self.ws.refunds, [])
        self.assertEqual(self.ws.labels[-1]["fee"], "8.00")

    def test_retry_rechecks_escalation_before_money(self):
        self._order("ORD-RETRY", [{"line_id": "L1", "name": "Camp stove", "price_paid": "110"}])
        self._ticket("T-RETRY", "ORD-RETRY", "The stove flared up and I burned my hand.")
        key = "retry|review|T-RETRY"
        self.fx.store.save_pending_task(key, "retry_ticket", {
            "product_id": "order-halden-1", "request_id": "req-retry",
            "kind": "ticket.created", "virtual_now": "2026-12-11T12:00:00Z",
            "payload": {"order_id": "ORD-RETRY", "ticket_id": "T-RETRY"},
            "policy_version": "1.0.0",
        })
        self.fx.orch.retry_pending_tasks_once()
        self.assertEqual(self.ws.statuses[-1]["status"], "with_person")
        self._assert_no_money("T-RETRY")
        task = self.fx.store.query_one("SELECT status FROM pending_tasks WHERE task_key=?", (key,))
        self.assertEqual(task["status"], "done")

    def test_redelivery_rechecks_escalation_before_money(self):
        self._order("ORD-RED", [{"line_id": "L1", "name": "Camp stove", "price_paid": "110"}])
        self._ticket("T-RED", "ORD-RED", "The stove flared up and I burned my hand.")
        r1 = self.fx.deliver_ticket("req-red-1", "T-RED")
        r2 = self.fx.deliver_ticket("req-red-2", "T-RED")
        self.assertEqual(r1["status"], "handled")
        self.assertEqual(r2["status"], "handled")
        self.assertEqual(self.ws.statuses[-1]["status"], "with_person")
        self._assert_no_money("T-RED")


if __name__ == "__main__":
    unittest.main()
