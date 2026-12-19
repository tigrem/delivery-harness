from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from halden_harness.orchestrator import Orchestrator, _git_sha
from halden_harness.product_gen import generate_product
from halden_harness.product_repo import ProductRepository, ProductRepositoryError
from halden_harness.store import Store
from halden_harness.world import WorldClient

from .fixture import HarnessFixture
from .test_missing_item_rule import RULE, SPOILED_RULE

CUTOFF_RULE = {
    "rule_id": "packing-cutoff-override", "kind": "packing_cutoff_override",
    "threshold": "0", "currency": "", "currency_symbol": "",
    "approval_channel": "", "approver": "", "source": "test",
    "text": "Thursday's packing cutoff moves to Tuesday 12:00",
    "details": {"from_day": "Thursday", "to_day": "Tuesday", "time": "12:00",
                "requires_write_capability": True},
}


class ProductWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.products = self.fx.tmpdir / "products"
        self.fx.orch.product_repos_dir = self.products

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

    def test_release_references_product_repository_commit(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        repo = ProductRepository(self.products, "order-halden-1",
                                 remote=self.fx.orch.product_git_remote)
        self.assertTrue(repo.head())
        self.assertNotEqual(repo.head(), _git_sha())  # never the harness HEAD
        self.assertTrue((repo.path / "desk.py").exists())
        self.assertTrue((repo.path / "checks.py").exists())
        self.assertTrue((repo.path / "issues").exists())
        release = json.loads((self.fx.artifacts_dir / "releases" /
                              "order-halden-1-1.0.0.json").read_text(encoding="utf-8"))
        self.assertEqual(release["release"]["repo_url"], repo.url)
        self.assertEqual(release["release"]["commit_sha"], repo.head())

    def test_product_version_commit_is_idempotent(self):
        repo = ProductRepository(self.products, "halden-order-1")
        repo.ensure()
        files = generate_product(product_id="halden-order-1", client_name="Halden Trail",
                                 version="1.0.0", mold={"client_name": "Halden Trail"},
                                 policy_record={"client_rules": []})
        repo.write_files(files)
        passed, output = repo.run_checks()
        self.assertTrue(passed, output)
        first = repo.record_version(order_id="o1", version="1.0.0", title="Halden Trail")
        repo.write_files(files)
        second = repo.record_version(order_id="o1", version="1.0.0", title="Halden Trail")
        self.assertEqual(first, second)
        self.assertEqual(repo.commit_count(), 1)

    def test_changed_content_for_same_version_is_rejected(self):
        repo = ProductRepository(self.products, "content-product")
        repo.ensure()
        files = generate_product(product_id="content-product", client_name="Demo",
                                 version="1.0.0", mold={}, policy_record={"client_rules": []})
        repo.write_files(files)
        self.assertTrue(repo.run_checks()[0])
        first = repo.record_version(order_id="o1", version="1.0.0", title="Demo")
        changed = dict(files)
        changed["policy.json"] = '{"changed": true}\n'
        repo.write_files(changed)
        with self.assertRaises(ProductRepositoryError):
            repo.record_version(order_id="o1", version="1.0.0", title="Demo")
        self.assertEqual(repo.head(), first)

    def test_bytecode_is_not_committed(self):
        repo = ProductRepository(self.products, "bytecode-product")
        repo.ensure()
        files = generate_product(product_id="bytecode-product", client_name="Demo",
                                 version="1.0.0", mold={}, policy_record={"client_rules": []})
        repo.write_files(files)
        self.assertTrue(repo.run_checks()[0])  # imports create __pycache__
        repo.record_version(order_id="o1", version="1.0.0", title="Demo")
        tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", "HEAD"],
                              cwd=repo.path, capture_output=True, text=True).stdout
        self.assertNotIn("__pycache__", tree)
        self.assertNotIn(".pyc", tree)
        self.assertIn(".gitignore", tree)

    def test_invalid_product_root_and_remote_are_rejected(self):
        harness_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "h.sqlite3")
            with self.assertRaises(ValueError):
                Orchestrator(store, Path(tmp) / "artifacts",
                             product_repos_dir=harness_root / "products")
            with self.assertRaises(ValueError):
                Orchestrator(store, Path(tmp) / "artifacts",
                             product_repos_dir=Path(tmp) / "products",
                             product_git_remote="https://github.com/tigrem/delivery-harness")

    def test_missing_product_configuration_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            orch = Orchestrator(Store(Path(tmp) / "h.sqlite3"), Path(tmp) / "artifacts")
            with self.assertRaises(ProductRepositoryError):
                orch._generate_product(product_id="p", client_name="c", order_id="o",
                                       version="1.0.0", mold={}, policy_record={},
                                       expected_rule_kinds=[])

    def test_concurrent_generation_is_serialized(self):
        barrier = threading.Barrier(2)
        results: list[str] = []

        def worker(marker: str) -> None:
            barrier.wait(timeout=5)
            try:
                self.fx.orch._generate_product(
                    product_id="shared-product", client_name="Client", order_id="o1",
                    version="1.0.0", mold={},
                    policy_record={"client_rules": [], "marker": marker},
                    expected_rule_kinds=[])
                results.append("ok")
            except Exception:
                results.append("error")

        threads = [threading.Thread(target=worker, args=(m,)) for m in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertEqual(sorted(results), ["error", "ok"])
        repo = ProductRepository(self.products, "shared-product")
        self.assertEqual(repo.commit_count(), 1)

    def test_independent_product_repositories_and_client_checks(self):
        larkspur = ProductRepository(self.products, "larkspur-order-1")
        halden = ProductRepository(self.products, "halden-order-1")
        self.assertNotEqual(larkspur.path, halden.path)
        larkspur.ensure()
        halden.ensure()

        rules = [RULE, SPOILED_RULE, CUTOFF_RULE]
        lark_files = generate_product(
            product_id="larkspur-order-1", client_name="Larkspur Pantry", version="1.1.0",
            mold={"client_name": "Larkspur Pantry"},
            policy_record={"client_rules": rules},
            expected_rule_kinds=[r["kind"] for r in rules],
        )
        larkspur.write_files(lark_files)
        passed, output = larkspur.run_checks()
        self.assertTrue(passed, output)
        self.assertIn("missing_item_decision", lark_files["desk.py"])
        self.assertIn("RefundDesk", lark_files["README.md"])
        policy = json.loads(lark_files["policy.json"])
        self.assertEqual({r["kind"] for r in policy["client_rules"]},
                         {r["kind"] for r in rules})

        halden_files = generate_product(
            product_id="halden-order-1", client_name="Halden Trail", version="1.0.0",
            mold={"client_name": "Halden Trail"}, policy_record={"client_rules": []})
        halden.write_files(halden_files)
        self.assertTrue(halden.run_checks()[0])
        self.assertNotEqual(larkspur.record_version(order_id="o2", version="1.1.0", title="L"),
                            halden.record_version(order_id="o1", version="1.0.0", title="H"))

    def test_generated_checks_fail_when_required_rule_missing(self):
        repo = ProductRepository(self.products, "missing-rule-product")
        repo.ensure()
        files = generate_product(
            product_id="missing-rule-product", client_name="Client", version="1.0.0",
            mold={}, policy_record={"client_rules": []},
            expected_rule_kinds=["missing_item_approval"],
        )
        repo.write_files(files)
        passed, output = repo.run_checks()
        self.assertFalse(passed)
        self.assertIn("required rule missing_item_approval", output)

    def test_failed_product_checks_prevent_release(self):
        with patch("halden_harness.orchestrator.generate_product",
                   return_value={"checks.py": "raise SystemExit(1)\n", "desk.py": ""}):
            self.fx.submit_new_halden()
            self.fx.wait_order("order-halden-1", "failed")
        self.assertEqual(self.fx.world_state.releases, [])
        self.assertIsNone(self.fx.store.active_policy("order-halden-1"))
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))

    def test_failed_repository_operation_prevents_release(self):
        blocker = self.fx.tmpdir / "products-is-a-file"
        blocker.write_text("x", encoding="utf-8")
        self.fx.orch.product_repos_dir = blocker
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1", "failed")
        self.assertEqual(self.fx.world_state.releases, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))

    def test_generic_change_needs_review_creates_no_product_version(self):
        self._submit_generic()
        repo = ProductRepository(self.products, "generic-order-1")
        before = repo.commit_count()
        res = self.fx.call("submit_order", {
            "order_id": "generic-change-1", "run_id": "run-generic", "kind": "change",
            "product_id": "generic-order-1", "client_name": "Acme Outfitters",
            "request_text": ("refunds for missing items over \u20ac20 need Aoife's approval in "
                             "#accounts. The approval limit is now $300."),
            "virtual_now": "2026-12-14T15:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("generic-change-1") or {}).get("state")
            == "needs_review",
        )
        self.assertEqual(repo.commit_count(), before)
        self.assertEqual(self.fx.store.active_policy("generic-order-1")["version"], "1.0.0")
        self.assertEqual(self.fx.world_state.change_reports, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='generic-order-1' AND version='1.1.0'"))


if __name__ == "__main__":
    unittest.main()
