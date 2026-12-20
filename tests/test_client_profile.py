from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from halden_harness.discovery import is_halden_order, run_discovery
from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class ClientClassificationTests(unittest.TestCase):
    def test_refund_vocabulary_is_not_a_client_identity(self):
        self.assertFalse(is_halden_order(
            "Acme Outfitters",
            "We need refunds and returns handled under our policy",
            brief_text='{"client_name": "Acme Outfitters"}',
        ))

    def test_halden_identity_is_recognised(self):
        self.assertTrue(is_halden_order("Halden Trail", "build the desk"))
        self.assertTrue(is_halden_order(
            "", "build the desk", brief_text='{"client_name": "Halden Trail"}'))
        self.assertTrue(is_halden_order("", "We are Halden Trail and need returns help"))


class ClientMoldTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.world = WorldClient(self.fx.world_server.url, "factory-token-test")

    def tearDown(self):
        self.world.close()
        self.fx.stop()

    def _mold(self, client_name: str, request_text: str) -> dict:
        _, _, mold = run_discovery(
            self.world, self.fx.store, order_id="order-disc", product_id="product-disc",
            client_name=client_name, request_text=request_text,
            artifacts_dir=self.fx.artifacts_dir,
        )
        return mold

    def test_halden_mold_keeps_halden_rules(self):
        mold = self._mold("Halden Trail", "returns policy")
        self.assertEqual(mold["client_profile"], "halden")
        self.assertEqual(mold["schema"], "halden-trail-mold/1")
        self.assertEqual(set(mold["requirements"]["rules"]),
                         {f"R{i}" for i in range(1, 13)})
        self.assertIn("Rosa", mold["requirements"]["success_metrics"])

    def test_non_halden_mold_does_not_claim_halden_rules(self):
        fake_view = {"brief": {"client_name": "Acme Outfitters"},
                     "people": self.fx.world_state.people}
        with patch.object(WorldClient, "view", return_value=fake_view):
            mold = self._mold("Acme Outfitters", "Build a refund app for our store.")
        self.assertEqual(mold["client_profile"], "generic")
        self.assertEqual(mold["schema"], "delivery-mold/1")
        self.assertEqual(mold["requirements"]["rules"], {})
        self.assertTrue(mold["requirements"]["defaults_marked"])
        self.assertIn("refund_engine", mold["requirements"]["defaults_marked"])
        dumped = json.dumps(mold["requirements"])
        signals = mold["requirements"].get("policy_signals") or []
        if signals:
            self.assertTrue(all(str(s["source"]).startswith("discovery:") for s in signals))
        # A client's verbatim words may be quoted as evidence, but the mold must
        # not claim Halden rules, identity or defaults as client requirements.
        non_evidence = {k: v for k, v in mold["requirements"].items()
                        if k != "policy_signals"}
        self.assertNotIn("Halden Trail Support", json.dumps(non_evidence))
        self.assertNotIn("Rosa", json.dumps(non_evidence))
        self.assertNotIn('"R1"', json.dumps(non_evidence))
        self.assertEqual(mold["requirements"]["rules"], {})
        self.assertNotIn("client_rules", mold["policy"])
        if "Halden Trail Support" in dumped:
            self.assertIn("Halden Trail Support", json.dumps(signals))
        self.assertIn("engine_defaults", mold["requirements"])


class BuildManifestTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def _manifest(self, product_id: str) -> dict:
        path = self.fx.artifacts_dir / "builds" / product_id / "1.0.0.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def _gate(self, product_id: str) -> dict:
        path = self.fx.artifacts_dir / "gates" / f"{product_id}-1.0.0.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_halden_manifest_lists_halden_rules(self):
        self.fx.submit_new_halden()
        self.fx.wait_order("order-halden-1")
        manifest = self._manifest("order-halden-1")
        self.assertEqual(manifest["client_profile"], "halden")
        self.assertEqual(manifest["rules"], [f"R{i}" for i in range(1, 13)])
        self.assertEqual(manifest["rules_source"], "client-discovery")
        self.assertEqual(self._gate("order-halden-1")["checks_scope"], "client-rules")

    def test_generic_manifest_does_not_list_halden_rules(self):
        fake_view = {"brief": {"client_name": "Acme Outfitters"},
                     "people": self.fx.world_state.people}
        with patch.object(WorldClient, "view", return_value=fake_view):
            res = self.fx.call("submit_order", {
                "order_id": "generic-order-1", "run_id": "run-generic", "kind": "new_product",
                "client_name": "Acme Outfitters",
                "request_text": "Build a refund app for our store.",
                "world": self.fx.world_config, "virtual_now": "2026-12-14T09:00:00Z",
            })
            self.assertTrue(res["accepted"], res)
            self.fx.wait_order("generic-order-1")
        manifest = self._manifest("generic-order-1")
        self.assertEqual(manifest["client_profile"], "generic")
        self.assertEqual(manifest["rules"], [])
        self.assertEqual(manifest["rules_source"], "engine-default")
        self.assertEqual(self._gate("generic-order-1")["checks_scope"], "engine-default")


if __name__ == "__main__":
    unittest.main()
