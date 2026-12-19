from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from halden_harness.__main__ import resume_orders
from halden_harness.store import Store
from halden_harness.world import WorldClient, WorldToolError, WorldTransientError

from .fixture import HarnessFixture
from .test_scenario import CHANGE_TEXT


class ChangeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.product = "order-halden-1"

    def tearDown(self):
        self.fx.stop()

    def _submit_change(self, order_id: str = "change-1", text: str = CHANGE_TEXT,
                       virtual_now: str = "2026-12-14T15:00:00Z") -> str:
        res = self.fx.call("submit_order", {
            "order_id": order_id, "run_id": "run-1", "kind": "change",
            "product_id": self.product, "client_name": "Halden Trail",
            "request_text": text, "virtual_now": virtual_now,
        })
        self.assertTrue(res["accepted"], res)
        return order_id

    def _wait_change(self, order_id: str, state: str, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.fx.store.get_change_order(order_id)
            if last and last.get("state") == state:
                return last
            time.sleep(0.02)
        self.fail(f"change {order_id} not {state}: {last}")

    def _add_order(self, order_id: str, price: str) -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": False, "delivery_date": "2026-12-01", "shipping_fee": "0",
            "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": price}],
        })

    def _add_ticket(self, ticket_id: str, order_id: str) -> None:
        self.fx.add_ticket(ticket_id, f"{order_id.lower()}@example.com", order_id,
                           "Unused refund.", order_number=order_id)

    def _releases(self, version: str) -> list[dict]:
        return self.fx.store.query_all(
            "SELECT * FROM releases WHERE product_id=? AND version=?", (self.product, version)
        )

    def _active_version(self) -> str:
        return self.fx.store.active_policy(self.product)["version"]

    def _add_refundable_order(self, order_id: str = "PEND") -> None:
        self.fx.world_state.add_order({
            "order_id": order_id, "customer_email": f"{order_id.lower()}@example.com",
            "gift": False, "delivery_date": "2026-12-01", "shipping_fee": "0",
            "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
        })
        self.fx.add_ticket(f"T-{order_id}", f"{order_id.lower()}@example.com", order_id,
                           "Unused refund.", order_number=order_id)

    def test_successful_report_then_activation_records_one_release(self):
        self._submit_change()
        row = self.fx.wait_order("change-1", "live")
        change = self._wait_change("change-1", "confirmed")
        self.assertEqual(change["base_version"], "1.0.0")
        self.assertEqual(change["target_version"], "1.1.0")
        self.assertEqual(change["report_attempts"], 1)
        self.assertEqual(row["release_version"], "1.1.0")
        self.assertEqual(self._active_version(), "1.1.0")
        self.assertEqual(len(self._releases("1.1.0")), 1)
        self.assertEqual([r["version"] for r in self.fx.world_state.change_reports], ["1.1.0"])

    def test_release_selection_immediately_before_and_at_change_time(self):
        # Deliveries are processed in arrival order. Out-of-order retries after the
        # change still select the active (new) policy; virtual-time pinning is not
        # implemented because the brief's wording for pre-change tickets is ambiguous.
        change_time = "2026-12-14T21:00:00Z"
        self._add_order("HO-BEFORE", "100")
        self._add_ticket("TK-BEFORE", "HO-BEFORE")
        before = self.fx.deliver_ticket("req-before", "TK-BEFORE",
                                        virtual_now="2026-12-14T20:59:00Z")
        self.assertEqual(before["served_by_version"], "1.0.0", before)

        self._submit_change(virtual_now=change_time)
        self.fx.wait_order("change-1", "live")

        self._add_order("HO-AT", "100")
        self._add_ticket("TK-AT", "HO-AT")
        at = self.fx.deliver_ticket("req-at", "TK-AT", virtual_now=change_time)
        self.assertEqual(at["served_by_version"], "1.1.0", at)

        self._add_order("HO-AFTER", "100")
        self._add_ticket("TK-AFTER", "HO-AFTER")
        after = self.fx.deliver_ticket("req-after", "TK-AFTER",
                                       virtual_now="2026-12-14T21:01:00Z")
        self.assertEqual(after["served_by_version"], "1.1.0", after)

    def test_release_1_1_0_approval_threshold_boundary(self):
        self._submit_change()
        self.fx.wait_order("change-1", "live")

        self._add_order("HO-LIMIT", "158")
        self._add_ticket("TK-LIMIT", "HO-LIMIT")
        at_limit = self.fx.deliver_ticket("req-limit", "TK-LIMIT")
        self.assertEqual(at_limit["status"], "handled", at_limit)
        self.assertEqual(self.fx.world_state.approval_requests, [])

        self._add_order("HO-OVER", "158.01")
        self._add_ticket("TK-OVER", "HO-OVER")
        over = self.fx.deliver_ticket("req-over", "TK-OVER")
        self.assertEqual(over["status"], "deferred", over)
        self.assertEqual(len(self.fx.world_state.approval_requests), 1)
        self.assertEqual(self.fx.world_state.approval_requests[0]["amount"], "150.01")

    def test_definite_report_rejection_keeps_base_policy_active(self):
        err = WorldToolError("report_change_live", "invalid_args: version rejected")
        with patch.object(WorldClient, "report_change_live", side_effect=err):
            self._submit_change()
            row = self.fx.wait_order("change-1", "failed")
            change = self._wait_change("change-1", "failed")
        self.assertIn("invalid_args", change["last_error"])
        self.assertEqual(row["stage"], "change_report_rejected")
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self._releases("1.1.0"), [])
        self.assertEqual(self.fx.world_state.change_reports, [])
        policies = {p["version"]: p["active"] for p in self.fx.store.query_all(
            "SELECT version, active FROM policies WHERE product_id=?", (self.product,))}
        self.assertEqual(policies, {"1.0.0": 1, "1.1.0": 0})

    def test_report_timeout_stays_pending_and_reconciles_after_restart(self):
        real = WorldClient.report_change_live
        calls = {"n": 0}

        def flaky(world_self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise WorldTransientError("report_change_live: timed out")
            return real(world_self, *args, **kwargs)

        with patch.object(WorldClient, "report_change_live", flaky):
            self._submit_change()
            change = self._wait_change("change-1", "report_pending")
            self.fx.wait_until(
                lambda: bool((self.fx.store.get_change_order("change-1") or {}).get("last_error"))
            )
            self.assertEqual(change["report_attempts"], 1)
            order = self.fx.store.get_order("change-1")
            self.assertEqual(order["state"], "deploying")
            self.assertEqual(order["stage"], "change_report_pending")
            # While reconciliation is pending the last confirmed policy keeps serving.
            self._add_refundable_order()
            r = self.fx.deliver_ticket("req-pend", "T-PEND")
            self.assertEqual(r["status"], "handled")
            self.assertEqual(r["served_by_version"], "1.0.0")
            self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "172.00")
        self.assertEqual(self._active_version(), "1.0.0")

        self.fx.restart_core()
        self.assertGreaterEqual(resume_orders(self.fx.store, self.fx.orch), 1)
        self.fx.wait_order("change-1", "live")
        change = self._wait_change("change-1", "confirmed")
        self.assertEqual(change["target_version"], "1.1.0")
        self.assertEqual(change["report_attempts"], 2)
        self.assertEqual(self._active_version(), "1.1.0")
        self.assertEqual(len(self._releases("1.1.0")), 1)
        self.assertEqual([r["version"] for r in self.fx.world_state.change_reports], ["1.1.0"])

        # A further resume is a no-op: no duplicate activation or release.
        self.assertEqual(resume_orders(self.fx.store, self.fx.orch), 0)
        self.assertEqual(len(self._releases("1.1.0")), 1)
        self.assertEqual([r["version"] for r in self.fx.world_state.change_reports], ["1.1.0"])

    def test_report_timeout_after_platform_applied_is_not_treated_as_failure(self):
        real = WorldClient.report_change_live
        calls = {"n": 0}

        def applied_then_lost(world_self, *args, **kwargs):
            calls["n"] += 1
            res = real(world_self, *args, **kwargs)
            if calls["n"] == 1:
                raise WorldTransientError("report_change_live: response lost after send")
            return res

        with patch.object(WorldClient, "report_change_live", applied_then_lost):
            self._submit_change()
            self._wait_change("change-1", "report_pending")
            self.fx.wait_until(
                lambda: bool((self.fx.store.get_change_order("change-1") or {}).get("last_error"))
            )
            order = self.fx.store.get_order("change-1")
            self.assertEqual(order["state"], "deploying")
            self.assertEqual(self._active_version(), "1.0.0")
            self.assertEqual(len(self.fx.world_state.change_reports), 1)

        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.wait_order("change-1", "live")
        # No query exists for a report's outcome, so reconciliation re-reports. The
        # mock records both sends; only one local release is created.
        self.assertEqual(len(self.fx.world_state.change_reports), 2)
        self.assertEqual(len(self._releases("1.1.0")), 1)
        self.assertEqual(self._active_version(), "1.1.0")

    def test_restart_from_reported_activates_without_second_report(self):
        with patch.object(Store, "activate_change_policy", side_effect=RuntimeError("db busy")):
            self._submit_change()
            self._wait_change("change-1", "reported")
            self.fx.wait_until(
                lambda: (self.fx.store.get_order("change-1") or {}).get("stage") == "change_activation_pending"
            )
        self.assertEqual(len(self.fx.world_state.change_reports), 1)
        self.assertEqual(self._active_version(), "1.0.0")

        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.wait_order("change-1", "live")
        self.assertEqual(len(self.fx.world_state.change_reports), 1)  # no second report
        self.assertEqual(len(self._releases("1.1.0")), 1)
        self.assertEqual(self._active_version(), "1.1.0")

    def test_delivery_after_change_resolves_order_without_echoed_id(self):
        self._submit_change()
        self.fx.wait_order("change-1", "live")
        # The documented world order shape has lines and flags but no echoed id.
        self.fx.world_state.orders["HO-150"] = {
            "customer": "cus-150", "email": "ho150@example.com",
            "delivered_on": "2026-12-01", "gift": False, "dispute_open": False,
            "lines": [{
                "line_id": "L1", "name": "Rain jacket", "price_paid": "100", "paid": 10000,
                "final_sale": False, "refunded": 0, "remaining": 10000,
            }],
        }
        self.fx.add_ticket("T-HO150", "ho150@example.com", "HO-150", "Unused refund.",
                           order_number="HO-150")
        r = self.fx.deliver_ticket("req-ho150", "T-HO150")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(r["served_by_version"], "1.1.0")
        self.assertEqual(self.fx.world_state.refunds[-1]["amount"], "92.00")

    def test_unrecognized_change_is_not_activated_or_reported(self):
        self._submit_change(order_id="change-unknown",
                            text="Please add a green banner to the internal dashboard.")
        change = self._wait_change("change-unknown", "needs_review")
        self.assertEqual(json.loads(change["parsed_json"]), {"recognized": False})
        # Base policy keeps serving; the candidate exists but is inactive.
        self.assertEqual(self._active_version(), "1.0.0")
        candidate = self.fx.store.query_one(
            "SELECT * FROM policies WHERE product_id=? AND version='1.1.0'", (self.product,))
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["active"], 0)
        # Nothing was released or reported to the platform.
        self.assertEqual(self._releases("1.1.0"), [])
        self.assertEqual(self.fx.world_state.change_reports, [])
        row = self.fx.store.get_order("change-unknown")
        self.assertEqual(row["stage"], "change_needs_review")
        self.assertIsNone(row["release_version"])
        self.assertIn("not understood", row["note"])

    def test_unrecognized_change_stays_unreported_after_restart(self):
        self._submit_change(order_id="change-unknown",
                            text="Please add a green banner to the internal dashboard.")
        self._wait_change("change-unknown", "needs_review")
        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self.assertEqual(self.fx.world_state.change_reports, [])
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("change-unknown")["state"], "needs_review")


if __name__ == "__main__":
    unittest.main()
