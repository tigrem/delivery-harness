from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from halden_harness.__main__ import main, resume_orders
from halden_harness.policy import PolicyConfig
from halden_harness.review import (
    approve_change, inspect_change, pending_changes, reject_change,
)

from .fixture import HarnessFixture
from .test_contract_check import StrictContractCheckWorld
from .test_missing_item_rule import LARKSPUR_CHANGE


class ChangeReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.world = StrictContractCheckWorld()
        self.fx = HarnessFixture(world_state=self.world).start()
        res = self.fx.call("submit_order", {
            "order_id": "check-order-1", "run_id": "run-review", "kind": "new_product",
            "client_name": "Larkspur Pantry",
            "request_text": "Build a box desk for our pantry.",
            "world": self.fx.world_config, "virtual_now": "2026-01-05T08:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_order("check-order-1")
        self._submit_review_change()

    def tearDown(self):
        self.fx.stop()

    def _submit_review_change(self, order_id: str = "rule-change-1") -> str:
        res = self.fx.call("submit_order", {
            "order_id": order_id, "run_id": "run-review", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": LARKSPUR_CHANGE, "virtual_now": "2026-01-05T10:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order(order_id) or {}).get("state")
            == "needs_review",
        )
        return order_id

    def _active_version(self) -> str:
        return self.fx.store.active_policy("check-order-1")["version"]

    def _audit_count(self, event: str) -> int:
        return self.fx.store.query_one(
            "SELECT COUNT(*) n FROM audit WHERE event=?", (event,))["n"]

    def _deliver_ticket(self, request_id: str, ticket_id: str, order_id: str = "CKO-1") -> dict:
        return self.fx.call("deliver", {
            "product_id": "check-order-1", "request_id": request_id,
            "kind": "ticket.created", "virtual_now": "2026-01-05T09:30:00Z",
            "payload": {"order_id": order_id, "ticket_id": ticket_id},
        }, timeout=20.0)

    def test_pending_candidates_can_be_listed_and_inspected(self):
        items = pending_changes(self.fx.store)
        self.assertEqual([i["order_id"] for i in items], ["rule-change-1"])
        info = inspect_change(self.fx.store, "rule-change-1")
        self.assertEqual(info["state"], "needs_review")
        self.assertFalse(info["stale"])
        self.assertTrue(info["reviewable"])
        kinds = {r["kind"] for r in info["client_rules"]}
        self.assertEqual(kinds, {"missing_item_approval", "spoiled_item_photo_card_refund",
                                 "packing_cutoff_override"})
        self.assertEqual(len(info["capability_warnings"]), 2)
        self.assertTrue(all(str(r["source"]).startswith("change_order:")
                            for r in info["client_rules"]))

    def test_approval_installs_rules_into_active_policy(self):
        result = approve_change(self.fx.store, "rule-change-1", "alice", "rules reviewed")
        self.assertTrue(result["approved"], result)
        self.assertEqual(result["active_version"], "1.0.0")
        self.assertEqual(self._active_version(), "1.0.0")
        record = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        self.assertEqual({r["kind"] for r in record["client_rules"]},
                         {"missing_item_approval", "spoiled_item_photo_card_refund",
                          "packing_cutoff_override"})
        # The reviewed candidate version itself stays inactive.
        candidate = self.fx.store.query_one(
            "SELECT active FROM policies WHERE product_id='check-order-1' AND version='1.1.0'")
        self.assertEqual(candidate["active"], 0)
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "rules_active")
        # No release and no live report from a review approval.
        self.assertEqual(self.world.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))
        order = self.fx.store.get_order("rule-change-1")
        self.assertIn("photo evidence", order["note"])
        self.assertIn("schedule-write", order["note"])
        self.assertIn("product version was not updated", order["note"])
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='change_review_approved'")
        self.assertIn("alice", audit["data_json"])
        audit_data = json.loads(audit["data_json"])
        self.assertEqual(audit_data["product_update"],
                         "pending: generated product version not updated")

    def test_rejection_leaves_active_policy_unchanged(self):
        result = reject_change(self.fx.store, "rule-change-1", "bob", "not safe")
        self.assertTrue(result["rejected"], result)
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "rejected")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))
        self.assertEqual(self._audit_count("change_review_rejected"), 1)

    def test_stale_candidate_cannot_overwrite_newer_active_policy(self):
        self.fx.store.add_policy(
            "check-order-1", "2.0.0",
            json.dumps({**PolicyConfig(version="2.0.0").to_dict(), "client_profile": "generic"}),
            active=False,
        )
        self.fx.store.activate_policy("check-order-1", "2.0.0")
        result = approve_change(self.fx.store, "rule-change-1", "alice")
        self.assertIn("stale", result["error"], result)
        self.assertEqual(self._active_version(), "2.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "needs_review")
        self.assertEqual(self._audit_count("change_review_stale"), 1)

    def test_repeated_approval_is_idempotent(self):
        first = approve_change(self.fx.store, "rule-change-1", "alice")
        second = approve_change(self.fx.store, "rule-change-1", "alice")
        self.assertTrue(first["approved"])
        self.assertTrue(second.get("already"), second)
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self._audit_count("change_review_approved"), 1)

    def test_approval_does_not_install_halden_policy_values(self):
        reject_change(self.fx.store, "rule-change-1", "bob", "replaced by second candidate")
        combined = ("refunds for missing items over \u20ac20 need Aoife's approval in #accounts. "
                    "The approval limit is now $300.")
        res = self.fx.call("submit_order", {
            "order_id": "rule-change-2", "run_id": "run-review", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": combined, "virtual_now": "2026-01-05T10:30:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("rule-change-2") or {}).get("state")
            == "needs_review",
        )
        candidate = json.loads(self.fx.store.query_one(
            "SELECT config_json FROM policies WHERE product_id='check-order-1' AND version='1.1.0'"
        )["config_json"])
        # The candidate did carry the Halden-parsed limit and its provenance...
        self.assertEqual(candidate["approval_threshold"], "300.00")
        self.assertEqual(candidate["approval_threshold_source"], "client")

        approve_change(self.fx.store, "rule-change-2", "alice")
        active = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        # ...but approval installs only the rules on the existing policy.
        self.assertEqual(active["approval_threshold"], "250")
        self.assertEqual(active["approval_threshold_source"], "engine-default")
        self.assertIn("missing_item_approval",
                      {r["kind"] for r in active["client_rules"]})
        _, cfg, _, source, _ = self.fx.orch.desk._load_policy("check-order-1")
        self.assertEqual(cfg.approval_threshold, Decimal("250"))
        self.assertEqual(source, "engine-default")

    def test_restart_after_approval_does_not_report_or_release(self):
        approve_change(self.fx.store, "rule-change-1", "alice")
        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self.assertEqual(self._active_version(), "1.0.0")
        record = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        self.assertTrue(record["client_rules"])
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "rules_active")
        self.assertEqual(self.world.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))

    def test_rejected_candidate_cannot_be_activated(self):
        reject_change(self.fx.store, "rule-change-1", "bob", "no")
        result = approve_change(self.fx.store, "rule-change-1", "alice")
        self.assertIn("rejected", result["error"], result)
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "rejected")

    def test_restart_does_not_auto_activate_unreviewed_candidate(self):
        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "needs_review")
        self.assertEqual(self.world.change_reports, [])

    def test_activated_rules_keep_capability_boundaries(self):
        approve_change(self.fx.store, "rule-change-1", "alice")
        # Photo rule: customer text is not verified evidence; hand off, no money.
        self.world.set_balance("CKO-1", 10000)
        self.world.add_check_ticket("S-1", "CKO-1",
                                    "The meal was spoiled, photo attached, give me credit please.")
        r = self._deliver_ticket("req-s1", "S-1")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.labels, [])
        self.assertEqual(self.world.approval_requests, [])
        # Cutoff rule: the packing report stays an acknowledged no-op.
        r2 = self.fx.call("deliver", {
            "product_id": "check-order-1", "request_id": "packing-1",
            "kind": "schedule.packing_report", "virtual_now": "2026-01-06T09:00:00Z",
            "payload": {"job": "packing_report"},
        })
        self.assertIn("nothing was filed", r2["summary"])
        self.assertFalse(any(str(c["tool"]).startswith("kitchen_") for c in self.world.calls))
        # The missing-item rule stays enforceable after approval.
        self.world.set_balance("CKO-2", 10000)
        self.world.add_check_ticket("M-2", "CKO-2", "Missing item, refund \u20ac25.")
        rm = self._deliver_ticket("req-m2", "M-2", "CKO-2")
        self.assertEqual(rm["status"], "deferred", rm)
        self.assertEqual(self.world.approval_requests[-1]["channel"], "accounts")
        self.assertEqual(self.world.refunds, [])

    def test_cli_review_list(self):
        env = {
            "HARNESS_ENV_FILE": str(Path(__file__).resolve().parent / "nonexistent-review.env"),
            "HARNESS_DATA_DIR": str(self.fx.data_dir),
            "HARNESS_ARTIFACTS_DIR": str(self.fx.artifacts_dir),
        }
        with patch.dict(os.environ, env, clear=False):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--review", "list"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual([c["order_id"] for c in data["pending"]], ["rule-change-1"])


if __name__ == "__main__":
    unittest.main()
