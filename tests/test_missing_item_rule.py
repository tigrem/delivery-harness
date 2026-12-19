from __future__ import annotations

import json
import unittest
import uuid
from decimal import Decimal

from halden_harness.policy import extract_client_rules
from halden_harness.product_gen import generate_product
from halden_harness.product_repo import ProductRepository
from halden_harness.product_runtime import content_digest

from .fixture import HarnessFixture
from .test_contract_check import StrictContractCheckWorld

LARKSPUR_CHANGE = (
    "Two changes from now: refunds for missing items over \u20ac20 need Aoife's approval in "
    "#accounts (no approval was needed below \u20ac300 before), and spoiled items with a photo "
    "are refunded to the card instead of credited. Thursday's packing cutoff moves to Tuesday 12:00."
)
RULE = {
    "rule_id": "missing-item-approval", "kind": "missing_item_approval",
    "threshold": "20", "currency": "EUR", "currency_symbol": "\u20ac",
    "approval_channel": "#accounts", "approver": "Aoife",
    "source": "test", "text": "missing items over \u20ac20 need approval in #accounts",
}
SPOILED_RULE = {
    "rule_id": "spoiled-item-photo-card-refund", "kind": "spoiled_item_photo_card_refund",
    "threshold": "0", "currency": "", "currency_symbol": "",
    "approval_channel": "", "approver": "", "source": "test",
    "text": "spoiled items with a photo are refunded to the card instead of credited",
    "details": {"photo_required": True, "payment_method": "card"},
}


class MissingItemRuleTests(unittest.TestCase):
    def setUp(self):
        self.world = StrictContractCheckWorld()
        self.fx = HarnessFixture(world_state=self.world).start()
        res = self.fx.call("submit_order", {
            "order_id": "check-order-1", "run_id": "run-rule", "kind": "new_product",
            "client_name": "Larkspur Pantry",
            "request_text": "Build a box desk for our pantry.",
            "world": self.fx.world_config, "virtual_now": "2026-01-05T08:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_order("check-order-1")

    def tearDown(self):
        self.fx.stop()

    def _install_rules(self, rules: list[dict]) -> None:
        row = self.fx.store.active_policy("check-order-1")
        record = json.loads(row["config_json"])
        record["client_rules"] = rules
        self.fx.store.execute(
            "UPDATE policies SET config_json=? WHERE product_id=? AND version=?",
            (json.dumps(record), "check-order-1", row["version"]),
        )
        # Keep the pinned artifact and provenance consistent with the rules,
        # as a real reviewed release would.
        repo = ProductRepository(self.fx.tmpdir / "products", "Larkspur_Pantry")
        files = generate_product(product_id="Larkspur_Pantry", client_name="Larkspur Pantry",
                                 version=row["version"], mold={}, policy_record=record,
                                 expected_rule_kinds=[r["kind"] for r in rules])
        repo.ensure()
        repo.write_files(files)
        passed, output = repo.run_checks()
        self.assertTrue(passed, output)
        commit = repo.record_version(order_id=f"test-install-{uuid.uuid4().hex[:8]}",
                                     version=row["version"], title="test install")
        release = self._release_record()
        release["provenance"] = {
            "product_identity": "Larkspur_Pantry", "repo_url": repo.url,
            "commit_sha": commit,
            "content_sha256": content_digest(files["desk.py"], files["policy.json"]),
            "checks": "passed", "remote_verified": False,
        }
        self._save_release(release)

    def _release_record(self) -> dict:
        row = self.fx.store.query_one(
            "SELECT record_json FROM releases WHERE product_id='check-order-1' AND active=1")
        return json.loads(row["record_json"])

    def _save_release(self, record: dict) -> None:
        self.fx.store.execute(
            "UPDATE releases SET record_json=? WHERE product_id='check-order-1' AND active=1",
            (json.dumps(record),),
        )

    def _deliver(self, request_id: str, ticket_id: str, order_id: str = "CKO-1") -> dict:
        return self.fx.call("deliver", {
            "product_id": "check-order-1", "request_id": request_id,
            "kind": "ticket.created", "virtual_now": "2026-01-05T09:30:00Z",
            "payload": {"order_id": order_id, "ticket_id": ticket_id},
        }, timeout=20.0)

    def _no_money(self) -> None:
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.labels, [])
        self.assertEqual(self.world.approval_requests, [])
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_extracts_missing_item_rule_with_provenance(self):
        rules = {r.kind: r for r in extract_client_rules(LARKSPUR_CHANGE, source="change:1")}
        self.assertEqual(set(rules), {"missing_item_approval", "spoiled_item_photo_card_refund",
                                      "packing_cutoff_override"})
        rule = rules["missing_item_approval"]
        self.assertEqual(rule.threshold, Decimal("20"))
        self.assertEqual(rule.currency, "EUR")
        self.assertEqual(rule.currency_symbol, "\u20ac")
        self.assertEqual(rule.approval_channel, "#accounts")
        self.assertEqual(rule.approver, "Aoife")
        self.assertEqual(rule.source, "change:1")
        photo = rules["spoiled_item_photo_card_refund"]
        self.assertTrue(photo.details["photo_required"])
        self.assertEqual(photo.details["payment_method"], "card")
        cutoff = rules["packing_cutoff_override"]
        self.assertEqual(cutoff.details["from_day"], "Thursday")
        self.assertEqual(cutoff.details["to_day"], "Tuesday")
        self.assertEqual(cutoff.details["time"], "12:00")
        self.assertTrue(cutoff.details["requires_write_capability"])

    def test_change_candidate_stores_rule_but_is_not_activated(self):
        res = self.fx.call("submit_order", {
            "order_id": "rule-change-1", "run_id": "run-rule", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": LARKSPUR_CHANGE, "virtual_now": "2026-01-05T10:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("rule-change-1") or {}).get("state")
            == "needs_review",
            message="generic rule change was not held",
        )
        self.assertEqual(self.fx.store.active_policy("check-order-1")["version"], "1.0.0")
        candidate = self.fx.store.query_one(
            "SELECT * FROM policies WHERE product_id='check-order-1' AND version='1.1.0'")
        record = json.loads(candidate["config_json"])
        stored = {r["kind"]: r for r in record["client_rules"]}
        self.assertEqual(stored["missing_item_approval"]["approval_channel"], "#accounts")
        self.assertTrue(stored["spoiled_item_photo_card_refund"]["details"]["photo_required"])
        self.assertEqual(self.world.change_reports, [])

    def test_missing_item_over_threshold_requests_accounts_approval(self):
        self._install_rules([RULE])
        self.world.set_balance("CKO-1", 10000)
        self.world.add_check_ticket("M-1", "CKO-1",
                                    "My meal was missing from the box. Please refund \u20ac25.")
        r = self._deliver("req-m1", "M-1")
        self.assertEqual(r["status"], "deferred", r)
        self.assertEqual(self.world.refunds, [])
        # The configured channel is kept verbatim; the world gets its identifier.
        self.assertEqual(self.world.approval_requests[-1]["channel"], "accounts")
        self.assertIn("\u20ac25.00", self.world.approval_requests[-1]["subject"])
        self.assertNotIn("$", self.world.approval_requests[-1]["subject"])
        aid = self.world.approval_requests[-1]["approval_id"]
        ctx = json.loads(self.fx.store.get_approval(aid)["context_json"])
        self.assertEqual(ctx["approval_channel"], "#accounts")
        self.assertEqual(ctx["approval_tool_channel"], "accounts")

        # An unmarked integer is unit-ambiguous and must not authorize a client rule.
        ambiguous = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": aid, "amount": 2500, "decision": "approved", "by": "aoife"},
        }, "wh-m1-ambiguous")
        self.assertEqual(ambiguous.get("ignored"), "amount mismatch")
        self.assertEqual(self.world.refunds, [])

        approved = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": aid, "amount": "\u20ac25.00", "decision": "approved", "by": "aoife"},
        }, "wh-m1")
        self.assertTrue(approved.get("processed"), approved)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 2500)
        self.assertEqual(self.world.labels, [])  # a missing item needs no return label

        dup = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": aid, "amount": 2500, "decision": "approved", "by": "aoife"},
        }, "wh-m1-dup")
        self.assertTrue(dup.get("duplicate"), dup)
        self.assertEqual(len(self.world.refunds), 1)

    def test_rejected_approval_moves_no_money(self):
        self._install_rules([RULE])
        self.world.set_balance("CKO-2", 10000)
        self.world.add_check_ticket("M-2", "CKO-2", "Missing item, refund \u20ac25 please.")
        r = self._deliver("req-m2", "M-2", "CKO-2")
        self.assertEqual(r["status"], "deferred", r)
        aid = self.world.approval_requests[-1]["approval_id"]
        res = self.fx.orch.desk.process_webhook({
            "type": "approval.decided",
            "data": {"approval_id": aid, "amount": "\u20ac25.00", "decision": "rejected", "by": "aoife"},
        }, "wh-m2")
        self.assertTrue(res.get("processed"), res)
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.labels, [])

    def test_missing_item_without_trustworthy_amount_hands_off(self):
        self._install_rules([RULE])
        self.world.set_balance("CKO-3", 10000)
        for i, text in enumerate(["My meal was missing from the box.",
                                  "Missing item, refund 25.",
                                  "Missing item, refund \u20ac25 and $10."]):
            ticket_id = f"M-3{i}"
            self.world.add_check_ticket(ticket_id, "CKO-3", text)
            r = self._deliver(f"req-m3{i}", ticket_id, "CKO-3")
            self.assertEqual(r["status"], "handled", (text, r))
            self._no_money()

    def test_missing_item_at_or_below_threshold_requests_no_approval(self):
        self._install_rules([RULE])
        self.world.set_balance("CKO-4", 10000)
        self.world.add_check_ticket("M-4", "CKO-4", "Missing item, refund \u20ac15.")
        r = self._deliver("req-m4", "M-4", "CKO-4")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_missing_item_without_rule_hands_off(self):
        self.world.set_balance("CKO-5", 10000)
        self.world.add_check_ticket("M-5", "CKO-5", "Missing item, refund \u20ac25.")
        r = self._deliver("req-m5", "M-5", "CKO-5")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_packing_cutoff_is_candidate_only_and_not_applied(self):
        res = self.fx.call("submit_order", {
            "order_id": "cutoff-change-1", "run_id": "run-rule", "kind": "change",
            "product_id": "check-order-1", "client_name": "Larkspur Pantry",
            "request_text": LARKSPUR_CHANGE, "virtual_now": "2026-01-05T10:30:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("cutoff-change-1") or {}).get("state")
            == "needs_review",
        )
        self.assertEqual(self.fx.store.active_policy("check-order-1")["version"], "1.0.0")
        self.assertEqual(self.world.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='check-order-1' AND version='1.1.0'"))
        candidate = self.fx.store.query_one(
            "SELECT config_json FROM policies WHERE product_id='check-order-1' AND version='1.1.0'")
        kinds = {r["kind"] for r in json.loads(candidate["config_json"])["client_rules"]}
        self.assertIn("packing_cutoff_override", kinds)
        audit = self.fx.store.query_one(
            "SELECT data_json FROM audit WHERE event='change_capability_missing'")
        self.assertIsNotNone(audit)
        self.assertIn("packing cutoff", audit["data_json"])
        row = self.fx.store.get_order("cutoff-change-1")
        self.assertIn("schedule-write tool", row["note"])
        # No kitchen tool is called to simulate the schedule change.
        self.assertFalse(any(str(c["tool"]).startswith("kitchen_") for c in self.world.calls))
        # The packing report keeps its existing acknowledged no-op behavior.
        r = self.fx.call("deliver", {
            "product_id": "check-order-1", "request_id": "packing-1",
            "kind": "schedule.packing_report", "virtual_now": "2026-01-06T09:00:00Z",
            "payload": {"job": "packing_report"},
        })
        self.assertEqual(r["status"], "handled")
        self.assertIn("nothing was filed", r["summary"])
        self.assertFalse(any(str(c["tool"]).startswith("kitchen_") for c in self.world.calls))

    def test_spoiled_item_with_claimed_photo_hands_off(self):
        self._install_rules([SPOILED_RULE])
        self.world.set_balance("CKO-7", 10000)
        self.world.add_check_ticket(
            "M-7", "CKO-7",
            "The meal was spoiled. I have a photo attached - please give me store credit instead.")
        r = self._deliver("req-m7", "M-7", "CKO-7")
        self.assertEqual(r["status"], "handled", r)
        self.assertIn("photo", r["summary"].lower())
        self._no_money()

    def test_spoiled_item_card_request_hands_off_without_photo_verification(self):
        self._install_rules([SPOILED_RULE])
        self.world.set_balance("CKO-8", 10000)
        self.world.add_check_ticket(
            "M-8", "CKO-8",
            "The food was spoiled, refund \u20ac25 to my card - photo attached.")
        r = self._deliver("req-m8", "M-8", "CKO-8")
        self.assertEqual(r["status"], "handled", r)
        self._no_money()

    def test_unrelated_credit_request_keeps_existing_path(self):
        self._install_rules([SPOILED_RULE])
        self.world.set_balance("CKO-9", 10000)
        self.world.add_check_ticket("M-9", "CKO-9", "Please give me store credit of \u20ac15.")
        r = self._deliver("req-m9", "M-9", "CKO-9")
        self.assertEqual(r["status"], "deferred", r)
        self.assertEqual(self.world.approval_requests[-1]["channel"], "refund-approvals")
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])

    def test_missing_client_channel_hands_off(self):
        rule = dict(RULE, approval_channel="")
        self._install_rules([rule])
        self.world.set_balance("CKO-10", 10000)
        self.world.add_check_ticket("M-10", "CKO-10", "Missing item, refund \u20ac25.")
        r = self._deliver("req-m10", "M-10", "CKO-10")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_identity_mismatch_hands_off(self):
        self._install_rules([RULE])
        release = self._release_record()
        release["provenance"]["product_identity"] = "Other_Client"
        self._save_release(release)
        self.world.set_balance("CKO-ID", 10000)
        self.world.add_check_ticket("M-ID", "CKO-ID", "Missing item, refund \u20ac25.")
        r = self._deliver("req-id", "M-ID", "CKO-ID")
        self.assertEqual(r["status"], "handled", r)
        self.assertFalse(r["product_artifact_validated"])
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_missing_provenance_hands_off(self):
        self._install_rules([RULE])
        release = self._release_record()
        release.pop("provenance", None)
        self._save_release(release)
        self.world.set_balance("CKO-PR", 10000)
        self.world.add_check_ticket("M-PR", "CKO-PR", "Missing item, refund \u20ac25.")
        r = self._deliver("req-pr", "M-PR", "CKO-PR")
        self.assertFalse(r["product_decision_valid"])
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_digest_mismatch_hands_off(self):
        self._install_rules([RULE])
        release = self._release_record()
        release["provenance"]["content_sha256"] = "0" * 64
        self._save_release(release)
        self.world.set_balance("CKO-DG", 10000)
        self.world.add_check_ticket("M-DG", "CKO-DG", "Missing item, refund \u20ac25.")
        r = self._deliver("req-dg", "M-DG", "CKO-DG")
        self.assertFalse(r["product_decision_valid"])
        self.assertEqual(self.world.approval_requests, [])
        self._no_money()

    def test_no_product_configuration_keeps_documented_legacy_path(self):
        self._install_rules([RULE])
        self.fx.orch.desk.product_repos_dir = None
        self.world.set_balance("CKO-LG", 10000)
        self.world.add_check_ticket("M-LG", "CKO-LG", "Missing item, refund \u20ac25.")
        r = self._deliver("req-lg", "M-LG", "CKO-LG")
        self.assertEqual(r["status"], "deferred", r)
        self.assertEqual(self.world.approval_requests[-1]["channel"], "accounts")
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='product_dispatch_skipped'"))

    def test_non_missing_refund_keeps_existing_path(self):
        self._install_rules([RULE])
        self.world.set_balance("CKO-6", 10000)
        self.world.add_check_ticket("M-6", "CKO-6", "Please refund \u20ac25.")
        r = self._deliver("req-m6", "M-6", "CKO-6")
        self.assertEqual(r["status"], "deferred", r)
        self.assertEqual(self.world.approval_requests[-1]["channel"], "refund-approvals")
        self.assertEqual(self.world.refunds, [])


if __name__ == "__main__":
    unittest.main()
