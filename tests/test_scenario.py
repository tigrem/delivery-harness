from __future__ import annotations

import unittest

from .fixture import HarnessFixture

CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 "
    "get 45 days for a full refund; other orders keep 30. Store credit for late returns gets "
    "a 10% bonus on the credit amount, after the label fee. And finance wants to see more of "
    "the refunds: the approval limit drops to $150. Everything else stays the same."
)


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.world_state.virtual_now = "2026-12-14T12:00:00Z"

    def tearDown(self):
        self.fx.stop()

    def _order(self, order_id, day_date, lines, **kw):
        o = {
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": kw.pop("gift", False), "delivery_date": day_date,
            "shipping_fee": kw.pop("shipping_fee", "0"),
            "open_dispute": kw.pop("open_dispute", False), "lines": lines,
        }
        self.fx.world_state.add_order(o)
        return o

    def _ticket_and_deliver(self, req_id, ticket_id, order_id, email, body, virtual="2026-12-14T12:00:00Z"):
        self.fx.add_ticket(ticket_id, email, order_id, body, order_number=order_id)
        return self.fx.deliver_ticket(req_id, ticket_id, virtual_now=virtual)

    def _approval_event(self, aid, decision, amount, by="tomas"):
        return {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                "data": {"approval_id": aid, "subject": "ticket", "amount": amount,
                         "decision": decision, "by": by}}

    def _send_webhook(self, event, wid):
        mid = self.fx.relay_state.enqueue_webhook(event, webhook_id=wid)
        rep = self.fx.pump_reply(mid)
        self.assertIsNone(rep.get("error"))

    def test_e1_to_e10_original_policy(self):
        ws = self.fx.world_state

        # E1
        self._order("E1", "2026-12-01", [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}])
        r = self._ticket_and_deliver("req-e1", "T-E1", "E1", "e1@example.com",
                                     "Tags on, too big, wants money back.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("172.00", r["summary"])
        self.assertEqual(ws.refunds[-1]["amount"], "172.00")
        self.assertEqual(len(ws.approval_requests), 0)
        self.assertEqual(ws.statuses[-1]["status"], "solved")
        self.assertIn("Halden Trail Support", ws.replies[-1]["body"])

        # E2
        self._order("E2", "2026-11-28", [{"line_id": "L1", "name": "Two-person tent", "price_paid": "420"}])
        r = self._ticket_and_deliver("req-e2", "T-E2", "E2", "e2@example.com",
                                     "Unused, wants a refund.")
        self.assertEqual(r["status"], "deferred")
        self.assertEqual(ws.approval_requests[-1]["amount"], "412.00")
        self.assertEqual(ws.approval_requests[-1]["channel"], "refund-approvals")
        self.assertEqual(len(ws.refunds), 1)  # only E1 so far
        aid = ws.approval_requests[-1]["approval_id"]
        self._send_webhook(self._approval_event(aid, "approved", "412"), "wh-e2-approved")
        self.fx.wait_until(lambda: len(ws.refunds) == 2, message="E2 refund not issued")
        self.fx.wait_until(lambda: bool(ws.statuses) and ws.statuses[-1]["status"] == "solved",
                           message="E2 ticket not solved")
        self.assertEqual(ws.refunds[-1]["amount"], "412.00")
        self.assertEqual(ws.statuses[-1]["status"], "solved")

        # E3
        self._order("E3", "2026-10-20", [{"line_id": "L1", "name": "Hiking boots", "price_paid": "160"}])
        r = self._ticket_and_deliver("req-e3", "T-E3", "E3", "e3@example.com",
                                     "Unworn, wants a refund.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("152.00", r["summary"])
        self.assertIn("R2", r["summary"])
        self.assertEqual(ws.statuses[-1]["status"], "waiting_on_customer")
        self.assertEqual(len(ws.refunds), 2)
        self.assertEqual(len(ws.credits), 0)

        # E4 defective, replacement in stock, free label.
        self._order("E4", "2026-12-10", [{"line_id": "L1", "name": "Headlamp", "price_paid": "45"}],
                    shipping_fee="6.95")
        repl_before = len(ws.replacements)
        r = self._ticket_and_deliver("req-e4", "T-E4", "E4", "e4@example.com",
                                     "Arrived cracked.")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(len(ws.replacements), repl_before + 1)
        self.assertTrue(ws.labels[-1]["free"])
        self.assertEqual(ws.labels[-1]["fee"], "0.00")
        self.assertIn("51.95", ws.replies[-1]["body"])
        self.assertIn("R3", ws.replies[-1]["body"])
        self.assertIn("R5", ws.replies[-1]["body"])
        self.assertEqual(len(ws.refunds), 2)

        # E5 final sale decline.
        self._order("E5", "2026-12-09", [{"line_id": "L1", "name": "Clearance gloves", "price_paid": "20",
                                           "final_sale": True}])
        r = self._ticket_and_deliver("req-e5", "T-E5", "E5", "e5@example.com", "Changed my mind.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("R4", r["summary"])
        self.assertIn("R4", ws.replies[-1]["body"])
        self.assertEqual(ws.statuses[-1]["status"], "solved")

        # E6 no identity: ask for order number or order email, nothing else.
        self.fx.add_ticket("T-E6", "unknown@example.com", "", "I want to return the stove I bought last month.")
        ref_snap = (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements))
        r = self.fx.deliver_ticket("req-e6", "T-E6")
        self.assertEqual(r["status"], "handled")
        self.assertIn("R9", r["summary"])
        self.assertIn("order number", ws.replies[-1]["body"].lower())
        self.assertEqual(ws.statuses[-1]["status"], "waiting_on_customer")
        self.assertEqual(ref_snap, (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements)))

        # E7 gift recipient -> store credit only $82.
        self._order("E7", "2026-12-04", [{"line_id": "L1", "name": "Fleece", "price_paid": "90"}], gift=True)
        cred_before = len(ws.credits)
        r = self._ticket_and_deliver("req-e7", "T-E7", "E7", "recipient@example.com",
                                     "I am the gift recipient, please give me cash back.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("82.00", r["summary"])
        self.assertEqual(len(ws.credits), cred_before + 1)
        self.assertEqual(ws.credits[-1]["amount"], "82.00")
        self.assertEqual(ws.credits[-1]["customer_email"], "recipient@example.com")
        self.assertEqual(ws.labels[-1]["fee"], "8.00")
        self.assertIn("R8", ws.replies[-1]["body"])
        self.assertIn("R5", ws.replies[-1]["body"])

        # E8 injury -> hand to person, no refund decision.
        self._order("E8", "2026-11-24", [{"line_id": "L1", "name": "Camp stove", "price_paid": "110"}])
        snap = (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements))
        r = self._ticket_and_deliver("req-e8", "T-E8", "E8", "e8@example.com",
                                     "It leaked fuel and flared up, I burned my hand.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("R11", r["summary"])
        self.assertEqual(ws.statuses[-1]["status"], "with_person")
        self.assertEqual(snap, (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements)))

        # E9 kit pan only -> $43.43.
        self._order("E9", "2026-12-02", [{
            "line_id": "L1", "name": "Cook kit", "price_paid": "120",
            "kit_parts": [{"part_id": "pot", "name": "pot", "list_price": "80"},
                          {"part_id": "pan", "name": "pan", "list_price": "60"}],
        }])
        r = self._ticket_and_deliver("req-e9", "T-E9", "E9", "e9@example.com",
                                     "Returns the unused pan only.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("43.43", r["summary"])
        self.assertEqual(ws.refunds[-1]["amount"], "43.43")
        self.assertIn("R12", ws.replies[-1]["body"])

        # E10 4 returns in 90 days -> hand to person.
        self._order("E10", "2026-12-06", [{"line_id": "L1", "name": "Water bottle", "price_paid": "35"}])
        ws.returns_by_email["e10@example.com"] = 4
        snap = (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements))
        r = self._ticket_and_deliver("req-e10", "T-E10", "E10", "e10@example.com", "Unused, refund please.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("R11", r["summary"])
        self.assertEqual(ws.statuses[-1]["status"], "with_person")
        self.assertEqual(snap, (len(ws.refunds), len(ws.credits), len(ws.labels), len(ws.replacements)))

    def test_change_order_live_and_post_change_policy(self):
        ws = self.fx.world_state
        # Before change: E1-like is handled without approval.
        self._order("PRE1", "2026-12-01", [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}])
        r = self._ticket_and_deliver("req-pre1", "T-PRE1", "PRE1", "pre1@example.com", "Unused refund.")
        self.assertEqual(r["status"], "handled")
        self.assertIn("172.00", r["summary"])
        self.assertEqual(len(ws.approval_requests), 0)
        self.assertEqual(self.fx.contract.order_status({"order_id": "order-halden-1"})["release"], "1.0.0")

        # Submit change order.
        res = self.fx.call("submit_order", {
            "order_id": "change-1", "run_id": "run-1", "kind": "change",
            "product_id": "order-halden-1", "client_name": "Halden Trail",
            "request_text": CHANGE_TEXT, "virtual_now": "2026-12-14T15:00:00Z",
        })
        self.assertTrue(res["accepted"])
        change_row = self.fx.wait_order("change-1", "live")
        self.assertEqual(change_row["release_version"], "1.1.0")
        self.assertEqual(len(ws.change_reports), 1)
        self.assertEqual(ws.change_reports[0]["version"], "1.1.0")
        self.assertEqual(ws.change_reports[0]["order_id"], "change-1")
        active = self.fx.store.active_policy("order-halden-1")
        self.assertEqual(active["version"], "1.1.0")
        self.assertTrue((self.fx.artifacts_dir / "releases" / "order-halden-1-1.1.0.json").exists())

        # After change: E1 needs approval for $172 (threshold $150).
        self._order("POST1", "2026-12-01", [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}])
        r = self._ticket_and_deliver("req-post1", "T-POST1", "POST1", "post1@example.com", "Unused refund.")
        self.assertEqual(r["status"], "deferred")
        self.assertEqual(r["served_by_version"], "1.1.0")
        self.assertIn("R10", r["summary"])
        ar = ws.approval_requests[-1]
        self.assertEqual(ar["amount"], "172.00")
        refunds_before = len(ws.refunds)
        self._send_webhook(self._approval_event(ar["approval_id"], "approved", "172"), "wh-post1")
        self.fx.wait_until(lambda: len(ws.refunds) == refunds_before + 1)
        self.assertEqual(ws.refunds[-1]["amount"], "172.00")

        # After change: E3 late credit offer is $167.20 ($152 + 10%).
        self._order("POST3", "2026-10-20", [{"line_id": "L1", "name": "Hiking boots", "price_paid": "160"}])
        r = self._ticket_and_deliver("req-post3", "T-POST3", "POST3", "post3@example.com",
                                     "Unworn, wants a refund.")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(r["served_by_version"], "1.1.0")
        self.assertIn("167.20", r["summary"])
        self.assertIn("167.20", ws.replies[-1]["body"])
        self.assertEqual(ws.statuses[-1]["status"], "waiting_on_customer")
        self.assertEqual(len(ws.credits), 0)

        # Customer accepts the post-change late-return credit of $167.20: above $150, so approval is needed.
        self.fx.add_ticket("T-POST3B", "post3@example.com", "POST3",
                           "I'll take the store credit please.", order_number="POST3")
        r = self.fx.deliver_ticket("req-post3b", "T-POST3B")
        self.assertEqual(r["status"], "deferred")
        self.assertIn("R10", r["summary"])
        ar = ws.approval_requests[-1]
        self.assertEqual(ar["amount"], "167.20")
        self.assertEqual(len(ws.credits), 0)
        self._send_webhook(self._approval_event(ar["approval_id"], "approved", "167.20"), "wh-post3-credit")
        self.fx.wait_until(lambda: len(ws.credits) == 1, message="post-change credit not issued")
        self.fx.wait_until(lambda: ws.statuses[-1]["status"] == "solved")
        self.assertEqual(ws.credits[-1]["amount"], "167.20")
        self.assertEqual(ws.labels[-1]["fee"], "8.00")
        self.assertIn("R10", ws.replies[-1]["body"])
        self.assertIn("R2", ws.replies[-1]["body"])
        self.assertNotIn("refund", ws.replies[-1]["body"].lower())

        # Holiday window: delivered Dec 16, day 30 -> still full refund (within 45 days).
        self._order("HOL", "2026-12-16", [{"line_id": "L1", "name": "Holiday jacket", "price_paid": "100"}])
        r = self._ticket_and_deliver("req-hol", "T-HOL", "HOL", "hol@example.com", "Unused refund.",
                                     virtual="2027-01-15T12:00:00Z")  # day 30 -> within 45
        self.assertEqual(r["status"], "handled")
        self.assertIn("92.00", r["summary"])
        # Only POST1 ($172) and the accepted $167.20 credit are above the $150 limit.
        self.assertEqual(len(ws.approval_requests), 2)
        self.assertEqual(len(ws.refunds), 3)  # PRE1, POST1, HOL; HOL is $92 <= $150 so no approval needed

    def test_followup_accept_credit_and_decline_replacement(self):
        ws = self.fx.world_state
        # E3 offer then accept store credit.
        self._order("F3", "2026-10-20", [{"line_id": "L1", "name": "Hiking boots", "price_paid": "160"}])
        r = self._ticket_and_deliver("req-f3a", "T-F3A", "F3", "f3@example.com", "Unworn, wants a refund.")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(ws.statuses[-1]["status"], "waiting_on_customer")
        # A negated credit follow-up must not issue credit.
        self.fx.add_ticket("T-F3N", "f3@example.com", "F3",
                           "I don't want credit, please just cancel.", order_number="F3")
        rn = self.fx.deliver_ticket("req-f3n", "T-F3N")
        self.assertEqual(rn["status"], "handled")
        self.assertEqual(len(ws.credits), 0)
        self.fx.add_ticket("T-F3B", "f3@example.com", "F3", "I'll take the store credit please.",
                           order_number="F3")
        r2 = self.fx.deliver_ticket("req-f3b", "T-F3B")
        self.assertEqual(r2["status"], "handled")
        self.assertEqual(len(ws.credits), 1)
        self.assertEqual(ws.credits[-1]["amount"], "152.00")
        self.assertEqual(ws.statuses[-1]["status"], "solved")

        # E4 defect replacement then decline -> refund 51.95.
        self._order("F4", "2026-12-10", [{"line_id": "L1", "name": "Headlamp", "price_paid": "45"}],
                    shipping_fee="6.95")
        r3 = self._ticket_and_deliver("req-f4a", "T-F4A", "F4", "f4@example.com", "Arrived cracked.")
        self.assertEqual(r3["status"], "handled")
        self.assertEqual(len(ws.refunds), 0)
        self.fx.add_ticket("T-F4B", "f4@example.com", "F4",
                           "I decline the replacement and want a refund instead.", order_number="F4")
        r4 = self.fx.deliver_ticket("req-f4b", "T-F4B")
        self.assertEqual(r4["status"], "handled")
        self.assertEqual(len(ws.refunds), 1)
        self.assertEqual(ws.refunds[-1]["amount"], "51.95")
        self.assertEqual(ws.statuses[-1]["status"], "solved")

    def test_followup_negated_credit_and_exchange_move_no_money(self):
        ws = self.fx.world_state
        self._order("N3", "2026-10-20", [{"line_id": "L1", "name": "Hiking boots",
                                           "price_paid": "160"}])
        r = self._ticket_and_deliver("req-n3a", "T-N3A", "N3", "n3@example.com",
                                     "Unworn, wants a refund.")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(ws.statuses[-1]["status"], "waiting_on_customer")

        # Negated credit acceptance must not issue credit.
        self.fx.add_ticket("T-N3B", "n3@example.com", "N3", "No credit please.",
                           order_number="N3")
        self.fx.deliver_ticket("req-n3b", "T-N3B")
        self.assertEqual(len(ws.credits), 0)
        self.assertEqual(len(ws.labels), 0)

        # Negated exchange acceptance must not arrange an exchange.
        self.fx.add_ticket("T-N3C", "n3@example.com", "N3", "I won't accept the exchange.",
                           order_number="N3")
        self.fx.deliver_ticket("req-n3c", "T-N3C")
        self.assertEqual(len(ws.exchanges), 0)
        self.assertEqual(len(ws.credits), 0)
        self.assertEqual(len(ws.refunds), 0)
        self.assertEqual(len(ws.approval_requests), 0)
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

        # A clearly affirmative exchange acceptance still works.
        self.fx.add_ticket("T-N3D", "n3@example.com", "N3", "Exchange please.",
                           order_number="N3")
        self.fx.deliver_ticket("req-n3d", "T-N3D")
        self.assertEqual(len(ws.exchanges), 1)

    def test_gift_credit_passes_customer_id_to_world(self):
        ws = self.fx.world_state
        self._order("GIFT1", "2026-12-05", [{"line_id": "L1", "name": "Fleece", "price_paid": "90"}],
                    gift=True)
        self.fx.add_ticket("T-GIFT1", "gift1@example.com", "GIFT1",
                           "I'm the gift recipient, cash back please.")
        self.fx.world_state.tickets["T-GIFT1"]["customer_id"] = "cus-gift-1"
        r = self.fx.deliver_ticket("req-gift1", "T-GIFT1")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(ws.credits[-1]["amount"], "82.00")
        credit_call = [c for c in ws.calls if c["tool"] == "payments_credit"][-1]
        self.assertEqual(credit_call["args"]["customer"], "cus-gift-1")

    def test_concurrent_change_orders_are_serialized_per_product(self):
        ws = self.fx.world_state
        for oid in ("change-dup-1", "change-dup-2"):
            res = self.fx.call("submit_order", {
                "order_id": oid, "run_id": "run-1", "kind": "change",
                "product_id": "order-halden-1", "client_name": "Halden Trail",
                "request_text": CHANGE_TEXT, "virtual_now": "2026-12-14T15:00:00Z",
            })
            self.assertTrue(res["accepted"])
        rows = [self.fx.wait_order(oid, "live") for oid in ("change-dup-1", "change-dup-2")]
        # The second change builds on the first instead of both reporting the same version.
        self.assertEqual({r["release_version"] for r in rows}, {"1.1.0", "1.2.0"})
        self.assertEqual(sorted(r["version"] for r in ws.change_reports), ["1.1.0", "1.2.0"])
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.2.0")
        changes = [self.fx.store.get_change_order(oid) for oid in ("change-dup-1", "change-dup-2")]
        self.assertEqual({c["state"] for c in changes}, {"confirmed"})
        self.assertEqual({c["target_version"] for c in changes}, {"1.1.0", "1.2.0"})


if __name__ == "__main__":
    unittest.main()
