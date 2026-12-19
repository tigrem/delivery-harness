from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from halden_harness.mcp_client import McpTransientError
from halden_harness.world import WorldClient, WorldToolError, WorldTransientError

from .fixture import HarnessFixture


class DeploymentRollbackTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def test_failed_mark_build_complete_rolls_back_activation(self):
        with patch.object(WorldClient, "mark_build_complete",
                          side_effect=WorldToolError("mark_build_complete", "timeout")):
            self.fx.submit_new_halden()
            self.fx.wait_order("order-halden-1", "failed")
        self.assertIsNone(self.fx.store.active_policy("order-halden-1"))
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='policy_activation_rolled_back'"))


class LogicalRedeliveryTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")

    def tearDown(self):
        self.fx.stop()

    def _order_and_ticket(self, order_id: str, ticket_id: str) -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": False, "delivery_date": "2026-12-01", "shipping_fee": "0",
            "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
        })
        self.fx.add_ticket(ticket_id, f"{order_id.lower()}@example.com", order_id,
                           "Unused, refund please.", order_number=order_id)

    def test_new_request_id_reuses_terminal_decision(self):
        self._order_and_ticket("ORD-R1", "T-R1")
        first = self.fx.deliver_ticket("req-r1-a", "T-R1")
        second = self.fx.deliver_ticket("req-r1-b", "T-R1")
        self.assertTrue(second.get("redelivery_reused"), second)
        self.assertEqual(first["summary"], second["summary"])
        self.assertEqual(len(self.fx.world_state.refunds), 1)

    def test_policy_change_invalidates_reused_decision(self):
        self._order_and_ticket("ORD-R2", "T-R2")
        self.fx.deliver_ticket("req-r2-a", "T-R2")
        active = self.fx.store.active_policy("order-halden-1")
        record = json.loads(active["config_json"])
        record["version"] = "1.1.0"
        self.fx.store.add_policy("order-halden-1", "1.1.0", json.dumps(record), active=False)
        self.fx.store.activate_policy("order-halden-1", "1.1.0")
        third = self.fx.deliver_ticket("req-r2-b", "T-R2")
        self.assertNotIn("redelivery_reused", third or {})

    def test_different_tickets_with_same_text_are_not_deduplicated(self):
        self._order_and_ticket("ORD-R3", "T-R3A")
        self._order_and_ticket("ORD-R3", "T-R3B")
        first = self.fx.deliver_ticket("req-r3-a", "T-R3A")
        second = self.fx.deliver_ticket("req-r3-b", "T-R3B")
        self.assertNotIn("redelivery_reused", first or {})
        self.assertNotIn("redelivery_reused", second or {})


class WorldTimeoutBudgetTests(unittest.TestCase):
    def test_call_is_bounded_by_remaining_deadline(self):
        class _Mcp:
            timeout = 10.0

            def __init__(self):
                self.timeouts = []

            def call_tool(self, name, args, *, timeout=None, retry_transient=True,
                          max_attempts=4):
                self.timeouts.append(timeout)
                raise McpTransientError("slow")

        world = WorldClient("http://unused.invalid/mcp", "token")
        world._mcp = _Mcp()
        world._tools = {"view": {"name": "view",
                                "inputSchema": {"type": "object", "properties": {}}}}
        with self.assertRaises(WorldTransientError):
            world._call("view", {}, max_elapsed=0.3)
        self.assertLessEqual(len(world._mcp.timeouts), 8)
        self.assertTrue(all(t is not None and t <= 10.0 for t in world._mcp.timeouts))
        self.assertTrue(all(b <= a for a, b in zip(world._mcp.timeouts, world._mcp.timeouts[1:])))


if __name__ == "__main__":
    unittest.main()
