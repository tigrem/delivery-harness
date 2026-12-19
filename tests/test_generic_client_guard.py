from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from halden_harness.desk import RefundDesk
from halden_harness.policy import PolicyConfig
from halden_harness.store import Store
from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class PolicyRecordProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "harness.sqlite3")
        self.desk = RefundDesk(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_round_trips_and_legacy_rows_default_to_halden(self):
        # Rows written before the profile was persisted are Halden-era records.
        self.store.add_policy("p", "1.0.0", json.dumps(PolicyConfig().to_dict()), active=True)
        self.assertEqual(self.desk._load_policy("p")[2], "halden")
        self.assertEqual(self.desk._load_policy("p")[3], "engine-default")

        generic = {**PolicyConfig(version="1.1.0").to_dict(), "client_profile": "generic",
                   "approval_threshold_source": "client"}
        self.store.add_policy("p", "1.1.0", json.dumps(generic), active=False)
        self.store.activate_policy("p", "1.1.0")
        version, _, profile, threshold_source, client_rules = self.desk._load_policy("p")
        self.assertEqual(version, "1.1.0")
        self.assertEqual(profile, "generic")
        self.assertEqual(threshold_source, "client")
        self.assertEqual(client_rules, [])


class GenericClientGuardTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _submit(self, client_name: str, order_id: str, request_text: str) -> None:
        fake_view = {"brief": {"client_name": client_name},
                     "people": self.fx.world_state.people}
        with patch.object(WorldClient, "view", return_value=fake_view):
            res = self.fx.call("submit_order", {
                "order_id": order_id, "run_id": f"run-{order_id}", "kind": "new_product",
                "client_name": client_name, "request_text": request_text,
                "world": self.fx.world_config, "virtual_now": "2026-12-14T09:00:00Z",
            })
            self.assertTrue(res["accepted"], res)
            self.fx.wait_order(order_id)

    def _add_refundable(self, order_id: str, ticket_id: str, email: str) -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": email, "gift": False,
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
        })
        self.fx.add_ticket(ticket_id, email, order_id, "Unused, refund please.",
                           order_number=order_id)

    def test_generic_client_cannot_refund_with_halden_defaults(self):
        self._submit("Acme Outfitters", "generic-order-1", "Build a refund app for our store.")
        record = json.loads(self.fx.store.active_policy("generic-order-1")["config_json"])
        self.assertEqual(record["client_profile"], "generic")
        self._add_refundable("ORD-GEN", "T-GEN", "gen@example.com")

        res = self.fx.deliver_ticket("req-gen", "T-GEN", product_id="generic-order-1")
        self.assertEqual(res["status"], "handled")
        self.assertIn("no money moved", res["summary"].lower())
        self.assertEqual(self.fx.world_state.refunds, [])
        self.assertEqual(self.fx.world_state.credits, [])
        self.assertEqual(self.fx.world_state.labels, [])
        self.assertEqual(self.fx.world_state.approval_requests, [])
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "with_person")

    def test_halden_client_still_refunds(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        record = json.loads(self.fx.store.active_policy("order-halden-1")["config_json"])
        self.assertEqual(record["client_profile"], "halden")
        self._add_refundable("ORD-HAL", "T-HAL", "hal@example.com")

        res = self.fx.deliver_ticket("req-hal", "T-HAL")
        self.assertEqual(res["status"], "handled")
        self.assertEqual(len(self.fx.world_state.refunds), 1)
        self.assertEqual(self.fx.world_state.refunds[0]["amount"], "172.00")
        self.assertEqual(self.fx.world_state.labels[-1]["fee"], "8.00")
        self.assertEqual(self.fx.world_state.statuses[-1]["status"], "solved")


if __name__ == "__main__":
    unittest.main()
