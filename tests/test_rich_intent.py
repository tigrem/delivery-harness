from __future__ import annotations

import unittest
from unittest.mock import patch

from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class RichIntentTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")

    def tearDown(self):
        self.fx.stop()

    def _order(self, order_id: str, *, delivered: str = "2026-12-01", price: str = "180",
               shipping: str = "0", name: str = "Item") -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": False, "delivery_date": delivered, "shipping_fee": shipping,
            "open_dispute": False,
            "lines": [{"line_id": "L1", "name": name, "price_paid": price}],
        })

    def _ticket(self, ticket_id: str, order_id: str, text: str) -> None:
        self.fx.add_ticket(ticket_id, f"{order_id.lower()}@example.com", order_id, text,
                           order_number=order_id)

    def _no_money(self) -> None:
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.credits, [])
        self.assertEqual(self.fx.world_state.labels, [])
        self.assertEqual(self.fx.world_state.approval_requests, [])
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_do_not_refund_does_not_move_money(self):
        self._order("ORD-NO")
        self._ticket("T-NO", "ORD-NO", "Do not refund \u20ac20.")
        r = self.fx.deliver_ticket("req-no", "T-NO")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "waiting_on_customer")
        self._no_money()

    def test_already_refunded_mention_does_not_move_money(self):
        self._order("ORD-DONE")
        self._ticket("T-DONE", "ORD-DONE", "I was already refunded \u20ac20.")
        r = self.fx.deliver_ticket("req-done", "T-DONE")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self._no_money()

    def test_maybe_refund_asks_for_clarification(self):
        self._order("ORD-MAYBE")
        self._ticket("T-MAYBE", "ORD-MAYBE", "Maybe refund \u20ac20?")
        r = self.fx.deliver_ticket("req-maybe", "T-MAYBE")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "waiting_on_customer")
        self._no_money()

    def test_refusal_with_remedy_hands_off(self):
        self._order("ORD-REM")
        self._ticket("T-REM", "ORD-REM",
                     "I don't want a refund, but please replace the item with a different color.")
        r = self.fx.deliver_ticket("req-rem", "T-REM")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self._no_money()

    def test_spoiled_item_replacement_request_executes(self):
        self._order("ORD-SPOIL")
        self._ticket("T-SPOIL", "ORD-SPOIL",
                     "I don't want a refund, but please replace the spoiled item.")
        r = self.fx.deliver_ticket("req-spoil", "T-SPOIL")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(self.fx.world_state.replacements), 1)
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.credits, [])
        self.assertTrue(all(l["fee"] == "0.00" for l in self.fx.world_state.labels))
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "solved")

    def test_spoiled_food_replace_request_executes(self):
        self._order("ORD-SPOIL2", name="Food box")
        self._ticket("T-SPOIL2", "ORD-SPOIL2", "The food was spoiled; please replace it.")
        r = self.fx.deliver_ticket("req-spoil2", "T-SPOIL2")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(self.fx.world_state.replacements), 1)
        self.assertEqual(self.fx.world_state.refunds, [])

    def test_spoiled_item_refusing_remedies_hands_off(self):
        self._order("ORD-SPOIL3", name="Food box")
        self._ticket("T-SPOIL3", "ORD-SPOIL3",
                     "The food was spoiled, but I don't want a replacement or a refund.")
        r = self.fx.deliver_ticket("req-spoil3", "T-SPOIL3")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.replacements, [])
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self._no_money()

    def test_contrastive_reversal_respects_requested_amount(self):
        self._order("ORD-REV")
        self._ticket("T-REV", "ORD-REV", "I don't want a refund; refund \u20ac20 instead.")
        r = self.fx.deliver_ticket("req-rev", "T-REV")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "20.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")
        self.assertEqual(self.fx.world_state.approval_requests, [])

    def test_ordinary_affirmative_request_unchanged(self):
        self._order("ORD-AFF")
        self._ticket("T-AFF", "ORD-AFF", "Unused, refund please.")
        self.fx.deliver_ticket("req-aff", "T-AFF")
        self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "172.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")

    def test_generic_client_declined_refund_hands_off(self):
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
        self._order("ORD-GEN")
        self._ticket("T-GEN", "ORD-GEN", "Do not refund \u20ac20.")
        r = self.fx.deliver_ticket("req-gen", "T-GEN", product_id="generic-order-1")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self._no_money()

    def test_unresolved_component_amount_clarifies(self):
        messages = [
            "I don't want a refund, but refund the shipping instead.",
            "I don't want a \u20ac20 refund, but refund the shipping instead.",
            "Please refund the shipping charge.",
        ]
        for i, text in enumerate(messages):
            self._order(f"ORD-C{i}")
            self._ticket(f"T-C{i}", f"ORD-C{i}", text)
            r = self.fx.deliver_ticket(f"req-c{i}", f"T-C{i}")
            self.assertEqual(r["status"], "handled", (text, r))
            self.assertIn("ambiguous", r["summary"].lower(), text)
            self.assertEqual(self.fx.world_state.statuses[-1]["status"], "waiting_on_customer",
                             text)
            self._no_money()

    def test_component_amount_that_is_stated_is_still_capped(self):
        self._order("ORD-CSHIP")
        self._ticket("T-CSHIP", "ORD-CSHIP",
                     "Please refund the shipping charge, which was \u20ac20.")
        r = self.fx.deliver_ticket("req-cship", "T-CSHIP")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "20.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")
        self.assertEqual(self.fx.world_state.approval_requests, [])

    def _defect_order(self, order_id: str = "ORD-REP") -> None:
        self._order(order_id, delivered="2026-12-10", price="45", shipping="6.95",
                    name="Headlamp")

    def test_replacement_refusal_does_not_execute_replacement(self):
        self._defect_order()
        self._ticket("T-REP", "ORD-REP", "I don't want a replacement, it arrived cracked.")
        r = self.fx.deliver_ticket("req-rep", "T-REP")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.replacements, [])
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")
        self._no_money()

    def test_replacement_refusal_with_refund_request_refunds_only(self):
        self._defect_order()
        self._ticket("T-REP2", "ORD-REP",
                     "It arrived cracked. I don't want a replacement, but I would like a refund.")
        r = self.fx.deliver_ticket("req-rep2", "T-REP2")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.replacements, [])
        self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "51.95")
        self.assertEqual(self.fx.world_state.approval_requests, [])

    def test_replacement_refusal_with_negated_refund_hands_off(self):
        self._defect_order()
        self._ticket("T-REP3", "ORD-REP",
                     "It arrived cracked. No replacement, please, and I don't want a refund.")
        r = self.fx.deliver_ticket("req-rep3", "T-REP3")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.fx.world_state.replacements, [])
        self._no_money()

    def test_normal_replacement_request_still_works(self):
        self._defect_order()
        self._ticket("T-REP4", "ORD-REP", "It arrived cracked and I want a replacement.")
        r = self.fx.deliver_ticket("req-rep4", "T-REP4")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(self.fx.world_state.replacements), 1)
        self.assertEqual(self.fx.world_state.refunds, [])

    def test_followup_declining_offer_does_not_move_money(self):
        self._order("ORD-DEF", delivered="2026-12-10", price="45", shipping="6.95",
                    name="Headlamp")
        self._ticket("T-DEF", "ORD-DEF", "It arrived cracked.")
        r = self.fx.deliver_ticket("req-def", "T-DEF")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(self.fx.world_state.replacements), 1)

        self.fx.add_ticket("T-DEF2", "ord-def@example.com", "ORD-DEF",
                           "I don't want a refund, just send the replacement.",
                           order_number="ORD-DEF")
        r2 = self.fx.deliver_ticket("req-def2", "T-DEF2")
        self.assertEqual(r2["status"], "handled")
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.credits, [])
        self.assertEqual(len(self.fx.world_state.replacements), 1)


if __name__ == "__main__":
    unittest.main()
