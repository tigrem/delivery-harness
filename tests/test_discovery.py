from __future__ import annotations

import unittest

from halden_harness.discovery import (
    PERSONA_FALLBACK, _match_persona, _policy_page_text, _reply_relevant, run_discovery,
)
from halden_harness.world import WorldClient

from .fixture import HarnessFixture


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()
        self.world = WorldClient(self.fx.world_server.url, "factory-token-test")

    def tearDown(self):
        self.world.close()
        self.fx.stop()

    def test_persona_matching_is_not_substring_based(self):
        people = self.fx.world_state.people
        # "tom" is a substring of "customer"; it must not route finance to Rosa.
        self.assertEqual(_match_persona(people, "tomas", PERSONA_FALLBACK["tomas"]), "tomas")
        self.assertEqual(_match_persona(people, "rosa", PERSONA_FALLBACK["rosa"]), "rosa")
        self.assertEqual(_match_persona(people, "ivy", PERSONA_FALLBACK["ivy"]), "ivy")
        self.assertEqual(_match_persona(people, "sam", PERSONA_FALLBACK["sam"]), "sam")

    def test_relevance_rejects_irrelevant_and_accepts_ranges(self):
        self.assertFalse(_reply_relevant("About 400 return and refund requests a week.", ["R10"]))
        self.assertTrue(_reply_relevant("Rules R1-R4 apply, including the return window.", ["R3"]))
        self.assertTrue(_reply_relevant("The approval limit is $250.", ["R10"]))

    def test_nested_policy_page_text(self):
        self.assertEqual(_policy_page_text({"page": {"body": "R1 text"}}), "R1 text")

    def test_discovery_reads_policy_pages_and_routes_rules_to_owners(self):
        _, _, mold = run_discovery(
            self.world, self.fx.store, order_id="order-disc", product_id="product-disc",
            client_name="Halden Trail", request_text="returns policy",
            artifacts_dir=self.fx.artifacts_dir,
        )
        self.assertEqual([p["id"] for p in mold["policy_pages"]],
                         ["returns-policy", "refunds-approvals"])
        self.assertEqual(mold["questions_asked"], len(mold["qa"]))
        self.assertTrue(all(q["relevant"] for q in mold["qa"]),
                        [(q["persona_id"], q["question"], q["reply"]) for q in mold["qa"] if not q["relevant"]])
        # Every R1-R12 is sourced from a person or a policy page, not a default.
        defaults = mold["requirements"]["defaults_marked"]
        for i in range(1, 13):
            self.assertNotIn(f"R{i}", defaults, (i, defaults))
        # Approval/fee/cap questions go to finance, never to customer operations.
        self.assertTrue(any(q["persona_id"] == "tomas" and "approval" in q["question"].lower()
                            for q in mold["qa"]))
        self.assertFalse(any(q["persona_id"] == "rosa" and "approval limit" in q["question"].lower()
                             for q in mold["qa"]))
        # The shipped conversation artifact records the pages too.
        import json
        conv = json.loads((self.fx.artifacts_dir / "conversations" / "order-disc.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(len(conv["policy_pages"]), 2)


if __name__ == "__main__":
    unittest.main()
