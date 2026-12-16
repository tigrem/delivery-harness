from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from halden_harness.desk import (
    _extract_order_candidates, _looks_not_found, resolve_order_identity,
)
from halden_harness.policy import ReturnItem, normalize_order
from halden_harness.util import money
from halden_harness.world import WorldClient, WorldError

from .fixture import HarnessFixture


class OrderLookupTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.world = WorldClient(self.fx.world_server.url, "app-token-test")

    def tearDown(self):
        self.world.close()
        self.fx.stop()

    def _order(self, **kw):
        base = {
            "customer": "cus-1", "email": "casey@example.com",
            "delivered_on": "2026-12-01", "gift": False, "dispute_open": False,
            "lines": [{
                "line_id": "L1", "sku": "SKU-1", "name": "Rain jacket", "paid": 18000,
                "list_price": 18000, "final_sale": False, "refunded": 0, "remaining": 18000,
            }],
        }
        base.update(kw)
        return base

    def test_flat_order_without_echoed_id_is_accepted(self):
        # The documented world response describes the order's fields but not an
        # echoed id; the successful lookup by order_id identifies it.
        self.fx.world_state.orders["HO-101"] = self._order()
        with patch.object(self.world, "amounts_in_minor_units", return_value=True):
            order, err = resolve_order_identity(self.world, order_number="HO-101", email="")
        self.assertIsNone(err)
        self.assertIsNotNone(order)
        self.assertEqual(order.order_id, "HO-101")
        self.assertEqual(order.customer_email, "casey@example.com")
        self.assertEqual(order.delivery_date, date(2026, 12, 1))
        self.assertEqual(order.lines[0].price_paid, money("180"))

    def test_nested_envelopes_are_unwrapped(self):
        inner = self._order(order_id="HO-102")
        for shaped in (
            {"order": inner},
            {"data": {"order": inner}},
            {"result": {"data": inner}},
            {"orders": [inner]},
        ):
            cands = _extract_order_candidates(shaped)
            self.assertEqual([c.order_id for c in cands], ["HO-102"], shaped)

    def test_find_orders_ids_are_resolved_to_orders(self):
        self.fx.world_state.orders["HO-103"] = self._order(email="id@example.com")
        with patch.object(self.world, "payments_find_orders", return_value={"orders": ["HO-103"]}):
            order, err = resolve_order_identity(self.world, order_number="", email="id@example.com")
        self.assertIsNone(err)
        self.assertIsNotNone(order)
        self.assertEqual(order.order_id, "HO-103")

    def test_multiple_orders_for_one_email_are_not_guessed(self):
        self.fx.world_state.orders["HO-104"] = self._order(email="multi@example.com")
        self.fx.world_state.orders["HO-105"] = self._order(email="multi@example.com")
        with patch.object(self.world, "payments_find_orders",
                          return_value={"orders": ["HO-104", "HO-105"]}) as find:
            order, _ = resolve_order_identity(self.world, order_number="", email="multi@example.com")
        self.assertIsNone(order)
        self.assertEqual(find.call_count, 1)
        # Never call get_order with an empty id (the schema requires minLength 1).
        get_calls = [c for c in self.fx.world_state.calls if c["tool"] == "payments_get_order"]
        self.assertEqual(get_calls, [])

    def test_empty_search_is_not_found_without_an_error(self):
        with patch.object(self.world, "payments_find_orders", return_value={"orders": []}):
            order, err = resolve_order_identity(self.world, order_number="", email="none@example.com")
        self.assertIsNone(order)
        self.assertIsNone(err)

    def test_unknown_order_error_is_recognised_as_not_found(self):
        order, err = resolve_order_identity(self.world, order_number="HO-NOPE", email="")
        self.assertIsNone(order)
        self.assertIsNotNone(err)
        self.assertTrue(_looks_not_found(err))

    def test_other_world_error_is_not_mistaken_for_missing_order(self):
        with patch.object(self.world, "payments_get_order",
                          side_effect=WorldError("database unavailable")):
            order, err = resolve_order_identity(self.world, order_number="HO-106", email="")
        self.assertIsNone(order)
        self.assertIsNotNone(err)
        self.assertFalse(_looks_not_found(err))

    def test_documented_order_fields_are_normalised(self):
        raw = self._order(
            dispute_open=True,
            lines=[
                {"line_id": "L1", "name": "Tent", "paid": 42000, "refunded": 5000, "remaining": 30000},
                {"line_id": "SHIP", "name": "Shipping", "paid": 695, "refunded": 0, "remaining": 695},
            ],
        )
        order = normalize_order(raw, money_minor=True)
        self.assertTrue(order.open_dispute)
        self.assertEqual(order.shipping_fee, money("6.95"))
        self.assertEqual(order.lines[0].remaining, money("300"))
        self.assertEqual(ReturnItem(order.lines[0]).cap_remaining, money("300"))
        self.assertEqual(normalize_order(self._order(customer="cus-9")).customer_id, "cus-9")


if __name__ == "__main__":
    unittest.main()
