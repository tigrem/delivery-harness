from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from halden_harness.product_gen import generate_product
from halden_harness.product_repo import ProductRepository
from halden_harness.product_runtime import (
    ProductRuntimeError, content_digest, invoke_decide, load_pinned_product, validate_decision,
)

RULE = {"rule_id": "missing-item-approval", "kind": "missing_item_approval",
        "threshold": "20", "currency": "EUR", "currency_symbol": "\u20ac",
        "approval_channel": "#accounts", "approver": "Aoife", "source": "test",
        "text": "missing items over \u20ac20 need approval", "details": {}}


class PinnedProductTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "products"
        self.cache = Path(self.tmp.name) / "runtime"
        self.repo = ProductRepository(self.root, "Client_One")
        self.repo.ensure()
        self.files = generate_product(product_id="Client_One", client_name="Client One",
                                     version="1.0.0", mold={},
                                     policy_record={"client_rules": [RULE],
                                                    "client_profile": "generic"})
        self.repo.write_files(self.files)
        self.assertTrue(self.repo.run_checks()[0])
        self.commit = self.repo.record_version(order_id="o1", version="1.0.0", title="Client One")
        self.digest = content_digest(self.files["desk.py"], self.files["policy.json"])

    def tearDown(self):
        self.tmp.cleanup()

    def _load(self, **overrides):
        params = {"version": "1.0.0", "commit": self.commit, "identity": "Client_One",
                  "expected_rules": [RULE], "expected_digest": self.digest,
                  "cache_root": self.cache}
        params.update(overrides)
        return load_pinned_product(self.repo, **params)

    def test_loads_the_exact_pinned_commit(self):
        pinned = self._load()
        self.assertEqual(pinned.commit, self.commit)
        self.assertEqual(pinned.digest, self.digest)
        decision = pinned.module.missing_item_decision("25", "EUR")
        self.assertTrue(decision["approval_required"])
        self.assertEqual(decision["channel"], "#accounts")

    def test_missing_commit_fails_closed(self):
        with self.assertRaises(ProductRuntimeError):
            self._load(commit="0" * 40)

    def test_digest_mismatch_fails_closed(self):
        with self.assertRaises(ProductRuntimeError):
            self._load(expected_digest="0" * 64)
        with self.assertRaises(ProductRuntimeError):
            self._load(expected_digest="")

    def test_identity_mismatch_fails_closed(self):
        with self.assertRaises(ProductRuntimeError):
            self._load(identity="Client_Two")

    def test_rules_mismatch_fails_closed(self):
        with self.assertRaises(ProductRuntimeError):
            self._load(expected_rules=[])

    def test_missing_artifact_fails_closed(self):
        other = ProductRepository(self.root, "Client_One")
        (other.path / "desk.py").unlink()
        other._git("add", "-A")
        other._git("-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q",
                   "-m", "no desk")
        with self.assertRaises(ProductRuntimeError):
            self._load(commit=other.head())

    def test_invalid_entry_contract_fails_closed(self):
        other = ProductRepository(self.root, "Client_One")
        (other.path / "desk.py").write_text("VALUE = 1\n", encoding="utf-8")
        other._git("add", "-A")
        other._git("-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-q",
                   "-m", "bad contract")
        policy = (other.path / "policy.json").read_text(encoding="utf-8")
        digest = content_digest("VALUE = 1\n", policy)
        with self.assertRaises(ProductRuntimeError):
            self._load(commit=other.head(), expected_digest=digest)

    def test_invoke_records_entry_when_decide_raises(self):
        class _Module:
            def decide(self, request):
                raise RuntimeError("boom")

        attempt = invoke_decide(SimpleNamespace(module=_Module()), {})
        self.assertTrue(attempt.invoked)
        self.assertIsNone(attempt.decision)
        self.assertIn("RuntimeError", attempt.error)

    def test_validate_decision_accepts_no_approval_without_channel(self):
        decision = validate_decision({"contract_version": "1", "rule_id": "r",
                                      "approval_required": False, "approval_channel": None,
                                      "reason": "below threshold"})
        self.assertFalse(decision.approval_required)
        self.assertIsNone(decision.approval_channel)

    def test_two_clients_are_isolated(self):
        second = ProductRepository(self.root, "Client_Two")
        second.ensure()
        files = generate_product(product_id="Client_Two", client_name="Client Two",
                                 version="1.0.0", mold={}, policy_record={"client_rules": []})
        second.write_files(files)
        self.assertTrue(second.run_checks()[0])
        commit = second.record_version(order_id="o2", version="1.0.0", title="Client Two")
        pinned = load_pinned_product(second, version="1.0.0", commit=commit,
                                     identity="Client_Two", expected_rules=[],
                                     expected_digest=content_digest(files["desk.py"],
                                                                    files["policy.json"]),
                                     cache_root=self.cache)
        self.assertEqual(pinned.identity, "Client_Two")
        with self.assertRaises(ProductRuntimeError):
            self._load(commit=commit)


if __name__ == "__main__":
    unittest.main()
