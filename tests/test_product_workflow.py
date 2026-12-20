from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from halden_harness.orchestrator import Orchestrator, _git_sha
from halden_harness.product_gen import generate_product
from halden_harness.product_provider import GhCliProvider, ProductProviderError
from halden_harness.product_repo import (
    ProductRepository, ProductRepositoryError, next_patch_version,
)
from halden_harness.store import Store
from halden_harness.world import WorldClient, WorldToolError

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
        repo = self.fx.orch._product_repository("order-halden-1")
        self.assertTrue(repo.head())
        self.assertNotEqual(repo.head(), _git_sha())  # never the harness HEAD
        self.assertTrue((repo.path / "desk.py").exists())
        self.assertTrue((repo.path / "checks.py").exists())
        self.assertTrue((repo.path / "issues").exists())
        release = json.loads((self.fx.artifacts_dir / "releases" /
                              "order-halden-1-1.0.0.json").read_text(encoding="utf-8"))
        self.assertEqual(release["release"]["repo_url"], repo.url)
        self.assertEqual(release["release"]["commit_sha"], repo.head())
        provenance = release["release"]["provenance"]
        self.assertEqual(provenance["product_identity"], "Halden_Trail")
        self.assertEqual(provenance["commit_sha"], repo.head())
        self.assertEqual(provenance["order_id"], "order-halden-1")
        self.assertEqual(provenance["version"], "1.0.0")
        self.assertEqual(provenance["checks"], "passed")
        self.assertFalse(provenance["remote_verified"])
        self.assertIsNone(provenance["verified_sha"])
        self.assertEqual(provenance["issue_url"],
                         "https://issues.example.invalid/harness/1")
        self.assertEqual([c[0] for c in self.fx.provider.calls],
                         ["ensure_repository", "create_issue", "publish"])

    def test_delivery_records_served_version_and_commit(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        repo = self.fx.orch._product_repository("order-halden-1")
        self.fx.world_state.add_order({
            "order_id": "ORD-AUD", "customer_email": "aud@example.com", "gift": False,
            "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
            "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
        })
        self.fx.add_ticket("T-AUD", "aud@example.com", "ORD-AUD", "Unused, refund please.",
                           order_number="ORD-AUD")
        r = self.fx.deliver_ticket("req-aud", "T-AUD")
        self.assertEqual(r["served_by_version"], "1.0.0")
        self.assertEqual(r["served_by_commit"], repo.head())
        stored = self.fx.store.query_one(
            "SELECT result_json FROM deliveries WHERE request_id='req-aud'")
        self.assertEqual(json.loads(stored["result_json"])["served_by_commit"], repo.head())

    def test_publish_failure_prevents_release(self):
        with patch.object(self.fx.provider, "publish", side_effect=RuntimeError("push failed")):
            self.fx.submit_new_halden()
            self.fx.wait_order("order-halden-1", "failed")
        self.assertEqual(self.fx.world_state.releases, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))

    def test_repository_creation_failure_prevents_release(self):
        with patch.object(self.fx.provider, "ensure_repository",
                          side_effect=RuntimeError("no permission")):
            self.fx.submit_new_halden()
            self.fx.wait_order("order-halden-1", "failed")
        self.assertEqual(self.fx.world_state.releases, [])
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))

    def test_real_git_push_and_remote_verification(self):
        remote = self.fx.tmpdir / "remotes" / "push-product.git"
        repo = ProductRepository(self.products, "push-product", remote=str(remote))
        repo.ensure()
        repo.ensure_remote()
        repo.ensure_remote()  # idempotent
        self.assertTrue(remote.exists())
        files = generate_product(product_id="push-product", client_name="Demo",
                                 version="1.0.0", mold={}, policy_record={"client_rules": []})
        repo.write_files(files)
        self.assertTrue(repo.run_checks()[0])
        commit = repo.record_version(order_id="o1", version="1.0.0", title="Demo")
        repo.push(commit)
        self.assertEqual(
            repo.verify_remote(commit, ["desk.py", "checks.py", "policy.json"]), commit)

        # A remote that moved past the release fails verification.
        repo.write_files({**files, "policy.json": '{"v": 2}\n'})
        newer = repo.record_version(order_id="o2", version="1.0.1", title="Demo")
        repo.push(newer)
        with self.assertRaises(ProductRepositoryError):
            repo.verify_remote(commit, ["desk.py"])

    def test_push_uses_the_intended_commit_not_head(self):
        remote = self.fx.tmpdir / "remotes" / "exact.git"
        repo = ProductRepository(self.products, "exact-product", remote=str(remote))
        repo.ensure()
        repo.ensure_remote()
        files = generate_product(product_id="exact-product", client_name="Demo",
                                 version="1.0.0", mold={}, policy_record={"client_rules": []})
        repo.write_files(files)
        self.assertTrue(repo.run_checks()[0])
        first = repo.record_version(order_id="o1", version="1.0.0", title="Demo")
        repo.write_files({**files, "policy.json": '{"v": 2}\n'})
        second = repo.record_version(order_id="o2", version="1.0.1", title="Demo")
        self.assertNotEqual(first, second)
        repo.push(first)  # HEAD is now the second commit
        remote_head = subprocess.run(
            ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"],
            capture_output=True, text=True).stdout.strip()
        self.assertEqual(remote_head, first)

    def test_concurrent_orders_for_one_client_share_one_lock(self):
        self._seed_product("seed-a", "order-a", "Shared Client")
        self._seed_product("seed-b", "order-b", "Shared Client")
        barrier = threading.Barrier(2)
        results: list[str] = []

        def worker(product_id: str, marker: str) -> None:
            barrier.wait(timeout=5)
            try:
                self.fx.orch._generate_product(
                    product_id=product_id, client_name="Shared Client", order_id=product_id,
                    version="1.0.0", mold={},
                    policy_record={"client_rules": [], "marker": marker},
                    expected_rule_kinds=[])
                results.append("ok")
            except Exception:
                results.append("error")

        threads = [threading.Thread(target=worker, args=(pid, pid))
                   for pid in ("order-a", "order-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        # Both orders share one repository; each commit must contain only its
        # own order's content (the shared identity lock prevents interleaving).
        self.assertEqual(sorted(results), ["ok", "ok"])
        repo = self.fx.orch._product_repository("order-a")
        self.assertEqual(repo.commit_count(), 2)
        log = subprocess.run(["git", "log", "--format=%H %s"], cwd=repo.path,
                             capture_output=True, text=True).stdout.splitlines()
        for entry in log:
            sha, subject = entry.split(" ", 1)
            order = "order-a" if "order-a" in subject else "order-b"
            policy_text = subprocess.run(["git", "show", f"{sha}:policy.json"],
                                         cwd=repo.path, capture_output=True, text=True).stdout
            self.assertEqual(json.loads(policy_text)["marker"], order, entry)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=repo.path,
                                        capture_output=True, text=True).stdout.strip(), "")

    def test_gh_provider_requires_cli(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch("halden_harness.product_provider.shutil.which", return_value=None), \
                patch.dict(os.environ, {"ProgramFiles": tmp}, clear=False):
            with self.assertRaises(ProductProviderError):
                GhCliProvider()

    def test_gh_provider_uses_windows_install_path_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "GitHub CLI" / "gh.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("", encoding="utf-8")
            with patch("halden_harness.product_provider.shutil.which", return_value=None), \
                    patch.dict(os.environ, {"ProgramFiles": tmp}, clear=False), \
                    patch("halden_harness.product_provider.os.name", "nt"):
                provider = GhCliProvider()
        self.assertEqual(provider.gh, str(exe))

    def _gh_provider(self, calls: list, *, view_rc: int = 0, create_rc: int = 0,
                     issue_rc: int = 0, stderr: str = "") -> GhCliProvider:
        def fake_run(args, **kwargs):
            calls.append(list(args))
            if args[1:3] == ["repo", "view"]:
                return subprocess.CompletedProcess(args, view_rc, "", "")
            if args[1:3] == ["repo", "create"]:
                return subprocess.CompletedProcess(args, create_rc, "", stderr)
            if args[1:3] == ["issue", "create"]:
                out = "https://github.com/example/repo/issues/1" if issue_rc == 0 else ""
                return subprocess.CompletedProcess(args, issue_rc, out, stderr)
            return subprocess.CompletedProcess(args, 1, "", "unexpected")
        for p in (patch("halden_harness.product_provider.shutil.which", return_value="gh"),
                  patch("halden_harness.product_provider.subprocess.run", side_effect=fake_run)):
            p.start()
            self.addCleanup(p.stop)
        return GhCliProvider()

    def test_gh_provider_reuses_existing_repository(self):
        calls: list = []
        provider = self._gh_provider(calls, view_rc=0)
        repo = ProductRepository(self.products, "gh-product",
                                 remote="https://github.com/example/gh-product.git")
        provider.ensure_repository(repo)
        self.assertFalse(any(c[1:3] == ["repo", "create"] for c in calls))

    def test_gh_provider_creates_missing_repository(self):
        calls: list = []
        provider = self._gh_provider(calls, view_rc=1)
        repo = ProductRepository(self.products, "gh-product",
                                 remote="https://github.com/example/gh-product.git")
        provider.ensure_repository(repo)
        self.assertTrue(any(c[1:3] == ["repo", "create"]
                            and "example/gh-product" in c for c in calls))

    def test_gh_provider_issue_creation(self):
        calls: list = []
        provider = self._gh_provider(calls)
        repo = ProductRepository(self.products, "gh-product",
                                 remote="https://github.com/example/gh-product.git")
        url = provider.create_issue(repo, title="T", body="B")
        self.assertEqual(url, "https://github.com/example/repo/issues/1")
        self.assertTrue(any(c[1:3] == ["issue", "create"] for c in calls))

    def test_gh_provider_error_redacts_tokens(self):
        calls: list = []
        provider = self._gh_provider(calls, view_rc=1, create_rc=1,
                                     stderr="denied for ghp_ABCDEFGHIJKLMNOPQRST")
        repo = ProductRepository(self.products, "gh-product",
                                 remote="https://github.com/example/gh-product.git")
        with self.assertRaises(ProductProviderError) as caught:
            provider.ensure_repository(repo)
        self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRST", str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))

    def _seed_product(self, order_id: str, product_id: str, client_name: str) -> None:
        self.fx.store.create_order({
            "order_id": order_id, "run_id": "run-seed", "kind": "new_product",
            "product_id": product_id, "client_name": client_name,
            "request_text": "seed", "world": {}, "virtual_now": "2026-01-01T00:00:00Z",
        }, {"accepted": True})

    def test_product_remote_template_resolves_distinct_urls(self):
        self._seed_product("seed-h", "halden-order-1", "Halden Trail")
        self._seed_product("seed-l", "larkspur-order-1", "Larkspur Pantry")
        self.fx.orch.product_git_remote = "https://products.example.invalid/{product_id}"
        halden = self.fx.orch._product_repository("halden-order-1")
        larkspur = self.fx.orch._product_repository("larkspur-order-1")
        self.assertNotEqual(halden.url, larkspur.url)
        self.assertEqual(halden.url, "https://products.example.invalid/Halden_Trail")
        self.assertEqual(larkspur.url, "https://products.example.invalid/Larkspur_Pantry")

    def test_multiple_orders_for_one_client_share_repository(self):
        self._seed_product("seed-1", "larkspur-order-1", "Larkspur Pantry")
        self._seed_product("seed-2", "larkspur-order-2", "Larkspur Pantry")
        first = self.fx.orch._product_repository("larkspur-order-1")
        second = self.fx.orch._product_repository("larkspur-order-2")
        self.assertEqual(first.path, second.path)
        self.assertEqual(first.url, second.url)

    def test_ambiguous_client_identity_fails_closed(self):
        self._seed_product("seed-1", "mixed-product", "Client One")
        self._seed_product("seed-2", "mixed-product", "Client Two")
        with self.assertRaises(ProductRepositoryError):
            self.fx.orch._product_repository("mixed-product")
        with self.assertRaises(ProductRepositoryError):
            self.fx.orch._product_repository("no-orders-product")

    def test_invalid_product_remote_template_fails_closed(self):
        self._seed_product("seed-a", "order-1", "Client One")
        self._seed_product("seed-b", "collision-product", "delivery-harness")
        self.fx.orch.product_git_remote = "https://products.example.invalid/{other}"
        with self.assertRaises(ValueError):
            self.fx.orch._product_repository("order-1")
        self.fx.orch.product_git_remote = "https://github.com/tigrem/{product_id}"
        with self.assertRaises(ValueError):
            self.fx.orch._product_repository("collision-product")

    def test_release_records_resolved_product_template_url(self):
        self.fx.orch.product_git_remote = "https://products.example.invalid/{product_id}"
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        release = json.loads((self.fx.artifacts_dir / "releases" /
                              "order-halden-1-1.0.0.json").read_text(encoding="utf-8"))
        self.assertEqual(release["release"]["repo_url"],
                         "https://products.example.invalid/Halden_Trail")

    def _seed_product_commit(self, version: str, content: str):
        repo = ProductRepository(self.products, "Halden_Trail",
                                 remote=self.fx.orch.product_git_remote)
        repo.ensure()
        repo.write_files({"desk.py": f"# {content}\n", "policy.json": "{}\n"})
        commit = repo.record_version(order_id="order-halden-1", version=version,
                                     title="pre-seeded")
        return repo, commit

    def test_next_patch_version(self):
        self.assertEqual(next_patch_version("1.0.0"), "1.0.1")
        self.assertEqual(next_patch_version("2.3.9"), "2.3.10")
        with self.assertRaises(ProductRepositoryError):
            next_patch_version("1.0")
        with self.assertRaises(ProductRepositoryError):
            next_patch_version("not-a-version")

    def test_clean_initial_release_is_1_0_0(self):
        self.fx.submit_new_halden()
        row = self.fx.wait_order("order-halden-1")
        self.assertEqual(row["release_version"], "1.0.0")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.0.0")
        self.assertTrue((self.fx.artifacts_dir / "releases" / "order-halden-1-1.0.0.json").exists())
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM policies WHERE product_id='order-halden-1' AND version='1.0.1'"))

    def test_conflicting_initial_version_recovers_to_patch(self):
        repo, old = self._seed_product_commit("1.0.0", "old")
        self.fx.submit_new_halden()
        row = self.fx.wait_order("order-halden-1")
        self.assertEqual(row["release_version"], "1.0.1")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.0.1")
        self.assertFalse((self.fx.artifacts_dir / "releases" / "order-halden-1-1.0.0.json").exists())
        release = json.loads((self.fx.artifacts_dir / "releases" / "order-halden-1-1.0.1.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(release["release"]["version"], "1.0.1")
        self.assertEqual(release["release"]["provenance"]["commit_sha"], repo.head())
        self.assertEqual(repo._git("cat-file", "-e", f"{old}^{{commit}}", check=False).returncode, 0)
        live = self.fx.store.query_one("SELECT data_json FROM audit WHERE event='release_live'")
        self.assertEqual(json.loads(live["data_json"])["version"], "1.0.1")

    def test_conflicting_candidate_patch_advances_again(self):
        self._seed_product_commit("1.0.0", "old-a")
        self._seed_product_commit("1.0.1", "old-b")
        self.fx.submit_new_halden()
        row = self.fx.wait_order("order-halden-1")
        self.assertEqual(row["release_version"], "1.0.2")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.0.2")

    def test_recovery_retry_is_idempotent(self):
        self._seed_product_commit("1.0.0", "old")
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        self.fx.orch._process_new_order("order-halden-1")
        self.assertEqual(self.fx.store.active_policy("order-halden-1")["version"], "1.0.1")
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM policies WHERE product_id='order-halden-1' AND version='1.0.2'"))
        self.assertEqual(self.fx.store.query_one(
            "SELECT COUNT(*) n FROM releases WHERE product_id='order-halden-1' AND version='1.0.1'")["n"], 1)

    def test_deploy_failure_after_recovery_rolls_back(self):
        self._seed_product_commit("1.0.0", "old")
        with patch.object(WorldClient, "mark_build_complete",
                          side_effect=WorldToolError("mark_build_complete", "timeout")):
            self.fx.submit_new_halden()
            self.fx.wait_order("order-halden-1", "failed")
        self.assertIsNone(self.fx.store.active_policy("order-halden-1"))
        self.assertIsNone(self.fx.store.query_one(
            "SELECT 1 FROM releases WHERE product_id='order-halden-1'"))
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='policy_activation_rolled_back'"))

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
        self._seed_product("seed-shared", "shared-product", "Shared Client")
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
        repo = ProductRepository(self.products, "Shared_Client")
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
        repo = self.fx.orch._product_repository("generic-order-1")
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
