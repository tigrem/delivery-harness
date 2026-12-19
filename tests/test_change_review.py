from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from halden_harness.__main__ import resume_orders
from halden_harness.policy import PolicyConfig
from halden_harness.world import WorldClient

from .fixture import HarnessFixture
from .test_scenario import CHANGE_TEXT


class GenericChangeReviewTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _submit_generic(self) -> None:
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

    def _submit_change(self, text: str, order_id: str = "generic-change-1") -> str:
        res = self.fx.call("submit_order", {
            "order_id": order_id, "run_id": "run-generic", "kind": "change",
            "product_id": "generic-order-1", "client_name": "Acme Outfitters",
            "request_text": text, "virtual_now": "2026-12-14T15:00:00Z",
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

    def _assert_held(self, order_id: str = "generic-change-1") -> None:
        change = self.fx.store.get_change_order(order_id)
        self.assertEqual(change["state"], "needs_review")
        self.assertEqual(json.loads(change["parsed_json"])["recognized"], True)
        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.0.0")
        self.assertEqual(self.fx.world_state.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='generic-order-1' AND version='1.1.0'"))
        row = self.fx.store.get_order(order_id)
        self.assertEqual(row["stage"], "change_needs_review")
        self.assertIsNone(row["release_version"])

    def test_recognized_generic_change_is_held_for_review(self):
        self._submit_generic()
        self._submit_change("The approval limit is now $100.")
        self._wait_change("generic-change-1", "needs_review")
        self._assert_held()

    def test_generic_change_stays_in_review_after_restart(self):
        self._submit_generic()
        self._submit_change("The approval limit is now $100.")
        self._wait_change("generic-change-1", "needs_review")
        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self._assert_held()

    def test_in_flight_generic_change_is_held_on_resume(self):
        self._submit_generic()
        # Simulate a change reported before the guard existed.
        self.fx.store.create_order({
            "order_id": "legacy-change", "run_id": "run-generic", "kind": "change",
            "product_id": "generic-order-1", "client_name": "Acme Outfitters",
            "request_text": "approval limit $100", "world": {},
            "virtual_now": "2026-12-14T15:00:00Z",
        }, {"accepted": True})
        self.fx.store.update_order("legacy-change", state="deploying")
        self.fx.store.create_change_order({
            "order_id": "legacy-change", "product_id": "generic-order-1",
            "base_version": "1.0.0", "target_version": "1.1.0",
            "config_json": json.dumps({**PolicyConfig().to_dict(),
                                       "client_profile": "generic"}),
            "parsed_json": json.dumps({"recognized": True}),
            "state": "reported",
        })

        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)

        change = self.fx.store.get_change_order("legacy-change")
        self.assertEqual(change["state"], "needs_review")
        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.0.0")
        self.assertEqual(self.fx.world_state.change_reports, [])

    def _seed_order(self, order_id: str, product_id: str = "generic-order-1") -> None:
        self.fx.store.create_order({
            "order_id": order_id, "run_id": "run-generic", "kind": "change",
            "product_id": product_id, "client_name": "", "request_text": "change",
            "world": {}, "virtual_now": "2026-12-14T15:00:00Z",
        }, {"accepted": True})
        self.fx.store.update_order(order_id, state="deploying")

    def _seed_activated_change(self, order_id: str, *, profile: str,
                               product_id: str = "generic-order-1",
                               base: str = "1.0.0", target: str = "1.1.0") -> None:
        self.fx.store.create_change_order({
            "order_id": order_id, "product_id": product_id,
            "base_version": base, "target_version": target,
            "config_json": json.dumps({**PolicyConfig(version=target).to_dict(),
                                       "client_profile": profile,
                                       "approval_threshold_source": "engine-default"}),
            "parsed_json": json.dumps({"recognized": True}),
            "state": "reported",
        })
        self.fx.store.add_policy(product_id, target,
                                 json.dumps({**PolicyConfig(version=target).to_dict(),
                                             "client_profile": profile}), active=False)
        self.fx.store.activate_change_policy(order_id, product_id, target)

    def test_activated_generic_change_is_rolled_back_not_released(self):
        self._submit_generic()
        self._seed_order("legacy-activated")
        self._seed_activated_change("legacy-activated", profile="generic")
        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.1.0")

        resume_orders(self.fx.store, self.fx.orch)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("legacy-activated") or {}).get("state")
            == "needs_review",
            message="activated generic change was not held",
        )

        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.0.0")
        row = self.fx.store.get_order("legacy-activated")
        self.assertEqual(row["stage"], "change_needs_review")
        self.assertIsNone(row["release_version"])
        self.assertEqual(self.fx.world_state.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='generic-order-1' AND version='1.1.0'"))
        self.assertFalse((self.fx.artifacts_dir / "releases" / "generic-order-1-1.1.0.json").exists())
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='change_live'"))
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='change_activated_generic_rollback'")
        self.assertIsNotNone(audit)
        self.assertIn("cannot be undone", audit["data_json"])

    def test_activated_generic_recovery_is_idempotent(self):
        self._submit_generic()
        self._seed_order("legacy-activated")
        self._seed_activated_change("legacy-activated", profile="generic")
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("legacy-activated") or {}).get("state")
            == "needs_review",
        )
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        count = self.fx.store.query_one(
            "SELECT COUNT(*) n FROM audit WHERE event='change_activated_generic_rollback'")["n"]
        self.assertEqual(count, 1)
        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("legacy-activated")["state"], "needs_review")

    def test_activated_halden_change_still_finalizes(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self._seed_order("legacy-halden", product_id="order-halden-1")
        self._seed_activated_change("legacy-halden", profile="halden",
                                    product_id="order-halden-1")
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("legacy-halden") or {}).get("state")
            == "confirmed",
            message="activated Halden change was not finalized",
        )
        row = self.fx.store.get_order("legacy-halden")
        self.assertEqual(row["state"], "live")
        self.assertEqual(row["release_version"], "1.1.0")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.1.0")
        self.assertTrue((self.fx.artifacts_dir / "releases" / "order-halden-1-1.1.0.json").exists())

    def test_halden_change_with_client_rules_is_held(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        res = self.fx.call("submit_order", {
            "order_id": "halden-rule-change", "run_id": "run-1", "kind": "change",
            "product_id": "order-halden-1", "client_name": "Halden Trail",
            "request_text": ("refunds for missing items over \u20ac20 need Aoife's approval in "
                             "#accounts. The approval limit is now $300."),
            "virtual_now": "2026-12-14T15:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("halden-rule-change") or {}).get("state")
            == "needs_review",
            message="client rules were auto-activated for a Halden change",
        )
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.0.0")
        self.assertEqual(self.fx.world_state.change_reports, [])

    def test_halden_recognized_change_still_activates(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        res = self.fx.call("submit_order", {
            "order_id": "halden-change-1", "run_id": "run-1", "kind": "change",
            "product_id": "order-halden-1", "client_name": "Halden Trail",
            "request_text": CHANGE_TEXT, "virtual_now": "2026-12-14T15:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_order("halden-change-1", "live")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.1.0")
        self.assertEqual(len(self.fx.world_state.change_reports), 1)


if __name__ == "__main__":
    unittest.main()
