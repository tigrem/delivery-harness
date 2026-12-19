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
from halden_harness.product_runtime import DecisionAttempt, ProductDecision
from halden_harness.review import (
    approve_change, inspect_change, pending_changes, reject_change,
)

from .fixture import HarnessFixture
from .test_contract_check import StrictContractCheckWorld
from .test_missing_item_rule import LARKSPUR_CHANGE


SUPPORTED_CHANGE = ("refunds for missing items over \u20ac20 need Aoife's approval in #accounts.")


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

    def _submit_review_change(self, order_id: str = "rule-change-1",
                              text: str = LARKSPUR_CHANGE) -> str:
        res = self.fx.call("submit_order", {
            "order_id": order_id, "run_id": "run-review", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": text, "virtual_now": "2026-01-05T10:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order(order_id) or {}).get("state")
            == "needs_review",
        )
        return order_id

    def _active_version(self) -> str:
        return self.fx.store.active_policy("check-order-1")["version"]

    def _approve(self, order_id: str = "rule-change-1", *, provider=None):
        return approve_change(
            self.fx.store, order_id, "alice",
            product_root=self.fx.tmpdir / "products",
            product_remote=self.fx.orch.product_git_remote,
            provider=provider or self.fx.provider,
        )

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

    def test_approval_releases_matching_product_version(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        result = self._approve("rule-change-sup")
        self.assertTrue(result["approved"], result)
        self.assertEqual(result["active_version"], "1.1.0")
        self.assertEqual(self._active_version(), "1.1.0")
        record = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        self.assertEqual({r["kind"] for r in record["client_rules"]},
                         {"missing_item_approval"})
        candidate = self.fx.store.query_one(
            "SELECT active FROM policies WHERE product_id='check-order-1' AND version='1.1.0'")
        self.assertEqual(candidate["active"], 1)
        self.assertEqual(self.fx.store.get_change_order("rule-change-sup")["state"], "rules_active")
        release = self.fx.store.query_one(
            "SELECT record_json FROM releases WHERE product_id='check-order-1' AND version='1.1.0'")
        self.assertIsNotNone(release)
        provenance = json.loads(release["record_json"])["provenance"]
        self.assertEqual(provenance["commit_sha"], result["commit_sha"])
        self.assertEqual(provenance["checks"], "passed")
        self.assertFalse(provenance["remote_verified"])
        self.assertIsNone(provenance["verified_sha"])
        self.assertEqual(provenance["issue_url"],
                         "https://issues.example.invalid/harness/1")
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.0.0'"))
        self.assertEqual(self.world.change_reports, [])
        order = self.fx.store.get_order("rule-change-sup")
        self.assertIn(result["commit_sha"], order["note"])
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='change_review_approved'")
        audit_data = json.loads(audit["data_json"])
        self.assertEqual(audit_data["reviewer"], "alice")
        self.assertEqual(audit_data["checks"], "passed")
        self.assertEqual(audit_data["commit_sha"], result["commit_sha"])

    def test_change_release_persists_remote_verification(self):
        class VerifyingProvider:
            def ensure_repository(self, repo):
                return None

            def create_issue(self, repo, *, title, body):
                return "https://issues.example.invalid/2"

            def publish(self, repo, commit, required_files):
                return commit

        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        result = self._approve("rule-change-sup", provider=VerifyingProvider())
        self.assertTrue(result.get("approved"), result)
        release = self.fx.store.query_one(
            "SELECT record_json FROM releases WHERE product_id='check-order-1' AND version='1.1.0'")
        provenance = json.loads(release["record_json"])["provenance"]
        self.assertTrue(provenance["remote_verified"])
        self.assertEqual(provenance["verified_sha"], result["commit_sha"])
        self.assertEqual(provenance["issue_url"], "https://issues.example.invalid/2")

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
        result = self._approve()
        self.assertIn("stale", result["error"], result)
        self.assertEqual(self._active_version(), "2.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-1")["state"], "needs_review")
        self.assertEqual(self._audit_count("change_review_stale"), 1)

    def test_repeated_approval_is_idempotent(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        first = self._approve("rule-change-sup")
        second = self._approve("rule-change-sup")
        self.assertTrue(first["approved"])
        self.assertTrue(second.get("already"), second)
        self.assertEqual(self._active_version(), "1.1.0")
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

        self._approve("rule-change-2")
        active = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        # ...but approval installs only the rules on the existing policy.
        self.assertEqual(active["approval_threshold"], "250")
        self.assertEqual(active["approval_threshold_source"], "engine-default")
        self.assertIn("missing_item_approval",
                      {r["kind"] for r in active["client_rules"]})
        _, cfg, _, source, _ = self.fx.orch.desk._load_policy("check-order-1")
        self.assertEqual(cfg.approval_threshold, Decimal("250"))
        self.assertEqual(source, "engine-default")

    def test_restart_after_approval_does_not_report_live(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        self._approve("rule-change-sup")
        self.fx.restart_core()
        resume_orders(self.fx.store, self.fx.orch)
        self.fx.drain(0.4)
        self.assertEqual(self._active_version(), "1.1.0")
        record = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        self.assertTrue(record["client_rules"])
        self.assertEqual(self.fx.store.get_change_order("rule-change-sup")["state"], "rules_active")
        self.assertEqual(self.world.change_reports, [])
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))

    def test_rejected_candidate_cannot_be_activated(self):
        reject_change(self.fx.store, "rule-change-1", "bob", "no")
        result = self._approve()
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
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        self._approve("rule-change-sup")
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
        # The pinned product decision, not just the stored rule, was used.
        self.assertTrue(rm.get("product_artifact_validated"), rm)
        self.assertTrue(rm.get("product_artifact_loaded"), rm)
        self.assertTrue(rm.get("product_entry_invoked"), rm)
        self.assertTrue(rm.get("product_decision_valid"), rm)
        self.assertEqual(rm.get("product_rule_id"), "missing-item-approval")
        release = self.fx.store.query_one(
            "SELECT record_json FROM releases WHERE product_id='check-order-1' AND version='1.1.0'")
        self.assertEqual(rm.get("product_commit"),
                         json.loads(release["record_json"])["provenance"]["commit_sha"])

    def test_malformed_product_output_hands_off_with_attribution(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        self._approve("rule-change-sup")
        self.world.set_balance("CKO-MAL", 10000)
        self.world.add_check_ticket("M-MAL", "CKO-MAL", "Missing item, refund \u20ac25.")
        before = len(self.world.approval_requests)
        with patch("halden_harness.desk.invoke_decide",
                   return_value=DecisionAttempt(invoked=True, decision=None, error="bad output")):
            r = self._deliver_ticket("req-mal", "M-MAL", "CKO-MAL")
        self.assertEqual(r["status"], "handled", r)
        self.assertTrue(r["product_entry_invoked"], r)
        self.assertFalse(r["product_decision_valid"], r)
        self.assertEqual(len(self.world.approval_requests), before)
        self.assertEqual(self.world.refunds, [])

    def test_untrusted_product_channel_fails_closed(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        self._approve("rule-change-sup")
        self.world.set_balance("CKO-X", 10000)
        self.world.add_check_ticket("M-X", "CKO-X", "Missing item, refund \u20ac25.")
        before = len(self.world.approval_requests)
        with patch("halden_harness.desk.invoke_decide",
                   return_value=DecisionAttempt(
                       invoked=True,
                       decision=ProductDecision(rule_id="missing-item-approval",
                                                approval_required=True,
                                                approval_channel="#evil", reason=""),
                       error="")):
            r = self._deliver_ticket("req-mx", "M-X", "CKO-X")
        self.assertEqual(r["status"], "handled", r)
        self.assertTrue(r.get("product_entry_invoked"), r)
        self.assertFalse(r.get("product_decision_valid"), r)
        self.assertEqual(len(self.world.approval_requests), before)
        self.assertEqual(self.world.refunds, [])

    def test_failed_publish_preserves_previous_release_and_recovers(self):
        class FailingProvider:
            def ensure_repository(self, repo):
                return None

            def create_issue(self, repo, *, title, body):
                return ""

            def publish(self, repo, commit, required_files):
                raise RuntimeError("push failed")

        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        result = self._approve("rule-change-sup", provider=FailingProvider())
        self.assertIn("product release failed", result["error"])
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-sup")["state"], "needs_review")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))

        retry = self._approve("rule-change-sup")
        self.assertTrue(retry["approved"], retry)
        self.assertEqual(self._active_version(), "1.1.0")
        self.assertEqual(self.fx.store.query_one(
            "SELECT COUNT(*) n FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"
        )["n"], 1)

    def test_failed_checks_preserve_previous_release(self):
        self._submit_review_change("rule-change-sup", SUPPORTED_CHANGE)
        with patch("halden_harness.review.generate_product",
                   return_value={"checks.py": "raise SystemExit(1)\n", "desk.py": ""}):
            result = self._approve("rule-change-sup")
        self.assertIn("product release failed", result["error"])
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-sup")["state"], "needs_review")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))

    def test_candidate_rules_from_another_change_are_not_mixed(self):
        # A second change from the same base overwrites the shared candidate row.
        res = self.fx.call("submit_order", {
            "order_id": "rule-change-2", "run_id": "run-review", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": "refunds for missing items over \u20ac20 need Aoife's approval in #accounts.",
            "virtual_now": "2026-01-05T10:15:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("rule-change-2") or {}).get("state")
            == "needs_review",
        )
        first = self._approve("rule-change-1")
        self.assertIn("different change order", first["error"])
        self.assertEqual(self._active_version(), "1.0.0")
        second = self._approve("rule-change-2")
        self.assertTrue(second["approved"], second)
        record = json.loads(self.fx.store.active_policy("check-order-1")["config_json"])
        self.assertEqual({r["kind"] for r in record["client_rules"]},
                         {"missing_item_approval"})

    def test_spoiled_rule_cannot_be_approved(self):
        self._submit_review_change(
            "rule-change-photo",
            "spoiled items with a photo are refunded to the card instead of credited.")
        before = list(self.fx.provider.calls)
        result = self._approve("rule-change-photo")
        self.assertIn("cannot approve", result["error"])
        self.assertIn("spoiled_item_photo_card_refund", result["error"])
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-photo")["state"],
                         "needs_review")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))
        self.assertEqual(self.fx.provider.calls, before)
        self.assertEqual(self._audit_count("change_review_blocked"), 1)

    def test_cutoff_rule_cannot_be_approved(self):
        self._submit_review_change(
            "rule-change-cutoff", "Thursday's packing cutoff moves to Tuesday 12:00.")
        before = list(self.fx.provider.calls)
        result = self._approve("rule-change-cutoff")
        self.assertIn("cannot approve", result["error"])
        self.assertIn("packing_cutoff_override", result["error"])
        self.assertEqual(self._active_version(), "1.0.0")
        self.assertEqual(self.fx.store.get_change_order("rule-change-cutoff")["state"],
                         "needs_review")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))
        self.assertEqual(self.fx.provider.calls, before)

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
