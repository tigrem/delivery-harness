from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from halden_harness.discovery import (
    GENERIC_MAX_QUESTIONS_PER_PERSON, GENERIC_MAX_TOTAL_QUESTIONS, run_discovery,
)
from halden_harness.store import Store
from halden_harness.world import WorldTransientError


class _FakeWorld:
    def __init__(self, view: dict, replies):
        self._view = view
        self._replies = replies
        self.calls: list[tuple[str, str]] = []

    def view(self) -> dict:
        return self._view

    def supports(self, tool: str) -> bool:
        return False

    def policy_list(self):
        return []

    def policy_read(self, page_id: str):
        return ""

    def ask_person(self, persona_id: str, question: str) -> str:
        self.calls.append((persona_id, question))
        return self._replies(persona_id, question, len(self.calls))


def _person(pid: str = "p1", role: str = "kitchen-operations",
            suggested: list[str] | None = None) -> dict:
    person = {"id": pid, "name": pid.title(), "role": role}
    if suggested is not None:
        person["suggested_questions"] = suggested
    return person


class GenericDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "harness.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, people: list[dict], replies, client_name: str = "Acme Outfitters"):
        world = _FakeWorld({"brief": {"client_name": client_name}, "people": people}, replies)
        _, _, mold = run_discovery(
            world, self.store, order_id="order-1", product_id="product-1",
            client_name=client_name, request_text="Build an app for our store.",
            artifacts_dir=None,
        )
        return world, mold

    def test_invited_followup_is_asked(self):
        answers = iter(["Ask me about the kitchen.", "We pack at dawn."])
        world, mold = self._run([_person()], lambda pid, q, n: next(answers))
        self.assertEqual(len(world.calls), 2)
        self.assertIn("kitchen", world.calls[1][1].lower())
        self.assertEqual(mold["qa"][1]["trigger"], "invited")

    def test_concrete_policy_statement_gets_followup(self):
        answers = iter(["Refunds above 20 euros need approval.", "Thanks, that is all."])
        world, mold = self._run([_person(role="accounts")], lambda pid, q, n: next(answers))
        self.assertEqual(len(world.calls), 2)
        self.assertIn("conditions", world.calls[1][1].lower())
        self.assertEqual(mold["qa"][1]["trigger"], "policy_statement")

    def test_suggested_questions_used_when_present(self):
        world, mold = self._run([_person(suggested=["What are your refund rules?"])],
                                lambda pid, q, n: "We refund within 30 days.")
        self.assertEqual(world.calls[0][1], "What are your refund rules?")
        self.assertEqual(mold["qa"][0]["trigger"], "suggested")

    def test_no_suggested_questions_falls_back_to_generic(self):
        world, _ = self._run([_person(suggested=[])], lambda pid, q, n: "Nothing more.")
        self.assertTrue(world.calls[0][1].startswith("As kitchen-operations: "))

    def test_calls_are_bounded_per_person_and_in_total(self):
        people = [_person(pid=f"p{i}") for i in range(8)]

        def replies(pid, question, n):
            return f"Refund rule number {n} applies."

        world, _ = self._run(people, replies)
        self.assertLessEqual(len(world.calls), GENERIC_MAX_TOTAL_QUESTIONS)
        per_person: dict[str, int] = {}
        for pid, _ in world.calls:
            per_person[pid] = per_person.get(pid, 0) + 1
        self.assertTrue(all(n <= GENERIC_MAX_QUESTIONS_PER_PERSON for n in per_person.values()))
        self.assertEqual(len(per_person), 4)  # 12 calls at 3 per person

    def test_duplicate_questions_are_deduped_after_normalization(self):
        # (first, duplicate variant, text actually sent). Suggested questions are
        # trimmed at ingestion (pre-existing); dedupe does not alter the text.
        variants = [
            ("What are your refund rules?", "what are your refund rules?",
             "What are your refund rules?"),
            ("  What are your refund rules?  ", "What are your refund rules?",
             "What are your refund rules?"),
            ("What are  your   refund rules?", "What are your refund rules?",
             "What are  your   refund rules?"),
        ]
        for first, second, expected in variants:
            with self.subTest(first=first, second=second):
                world, _ = self._run([_person(suggested=[first, second])],
                                     lambda pid, q, n: "Nothing more.")
                self.assertEqual(len(world.calls), 1)
                # Deduplication only: the queued text is what was asked, not the key.
                self.assertEqual(world.calls[0][1], expected)

    def test_ask_person_failure_is_recorded_without_statement(self):
        def replies(pid, question, n):
            if n == 1:
                return "Refund rule applies."
            raise RuntimeError("persona unavailable")

        world, mold = self._run([_person()], replies)
        self.assertEqual(len(world.calls), 2)
        self.assertLessEqual(len(world.calls), GENERIC_MAX_TOTAL_QUESTIONS)
        self.assertEqual(mold["questions_asked"], len(mold["qa"]))
        self.assertEqual(len(mold["qa"]), 2)
        failed = mold["qa"][1]
        self.assertEqual(failed["persona_id"], "p1")
        self.assertEqual(failed["reply"], "")
        # Only the successful response becomes a discovered statement.
        self.assertEqual(len(mold["discovered_statements"]), 1)
        self.assertEqual(mold["discovered_statements"][0]["response"], "Refund rule applies.")
        audit = self.store.query_one(
            "SELECT data_json FROM audit WHERE event='ask_person_failed'")
        self.assertIsNotNone(audit)
        self.assertIn("p1", audit["data_json"])
        self.assertIn("RuntimeError", audit["data_json"])
        self.assertNotIn("persona unavailable", audit["data_json"])

    def test_statements_are_verbatim_with_provenance(self):
        world, mold = self._run([_person()], lambda pid, q, n: "Ask me about cutoffs.")
        self.assertEqual(mold["requirements"]["rules"], {})
        statements = mold["discovered_statements"]
        self.assertTrue(statements)
        first = statements[0]
        for key in ("persona_id", "question", "response", "source", "tool", "trigger", "turn"):
            self.assertIn(key, first)
        self.assertEqual(first["persona_id"], "p1")
        self.assertEqual(first["response"], "Ask me about cutoffs.")
        self.assertEqual(first["source"], "ask_person")
        self.assertEqual(first["tool"], "ask_person")
        self.assertEqual(mold["questions_asked"], len(mold["qa"]))

    def test_explicit_rule_statement_becomes_candidate_only(self):
        world, mold = self._run(
            [_person(role="accounts")],
            lambda pid, q, n: ("refunds for missing items over \u20ac20 need Aoife's approval "
                               "in #accounts."),
        )
        self.assertEqual(mold["requirements"]["rules"], {})
        candidates = mold["requirements"]["discovered_rule_candidates"]
        kinds = {c["kind"] for c in candidates}
        self.assertIn("missing_item_approval", kinds)
        self.assertEqual(candidates[0]["source"], "discovery:p1")

    def test_policy_signals_preserve_evidence_without_activating_rules(self):
        reply = ("Missing items are refunded to the card at the meal's price. "
                 "Spoiled items get store credit for the meal, and only with a photo.")
        _, mold = self._run([_person(role="accounts")], lambda pid, q, n: reply)
        signals = mold["requirements"]["policy_signals"]
        self.assertGreaterEqual(len(signals), 1)
        first = signals[0]
        self.assertEqual(first["persona_id"], "p1")
        self.assertEqual(first["role"], "accounts")
        self.assertEqual(first["response"], reply)
        self.assertEqual(first["source"], "discovery:p1")
        self.assertTrue(first["question"])
        # Evidence only: no executable rule is created.
        self.assertEqual(mold["requirements"]["rules"], {})
        self.assertNotIn("client_rules", mold["policy"])

    def test_photo_dependent_credit_is_preserved(self):
        _, mold = self._run([_person()], lambda pid, q, n:
                            "Spoiled items get store credit only with a photo.")
        self.assertGreaterEqual(len(mold["requirements"]["policy_signals"]), 1)

    def test_threshold_and_channel_evidence_is_preserved(self):
        _, mold = self._run([_person()], lambda pid, q, n:
                            "Approval is required above \u20ac20 in #accounts.")
        self.assertGreaterEqual(len(mold["requirements"]["policy_signals"]), 1)

    def test_vague_reply_creates_no_rule_candidate(self):
        _, mold = self._run([_person()], lambda pid, q, n: "We just want customers happy.")
        self.assertEqual(mold["requirements"]["discovered_rule_candidates"], [])
        self.assertEqual(mold["requirements"]["policy_signals"], [])

    def test_transient_ask_failure_is_recorded(self):
        def replies(pid, question, n):
            raise WorldTransientError("world down")

        _, mold = self._run([_person()], replies)
        failures = mold["requirements"]["discovery_failures"]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["persona_id"], "p1")
        self.assertEqual(failures[0]["error_type"], "WorldTransientError")

    def test_transient_failure_retries_once(self):
        state = {"n": 0}

        def replies(pid, question, n):
            state["n"] += 1
            if state["n"] == 1:
                raise WorldTransientError("world down")
            return "All good."

        world, mold = self._run([_person()], replies)
        self.assertEqual(len(world.calls), 2)
        self.assertEqual(mold["requirements"]["discovery_failures"], [])

    def test_halden_discovery_is_unchanged(self):
        people = [
            {"id": "rosa", "name": "Rosa Mendes", "role": "head of customer operations"},
            {"id": "tomas", "name": "Tomás Reyes", "role": "finance lead"},
            {"id": "ivy", "name": "Ivy Chen", "role": "support team lead"},
            {"id": "sam", "name": "Sam Okoro", "role": "it"},
        ]
        world, mold = self._run(people, lambda pid, q, n: "We follow the published policy.",
                                client_name="Halden Trail")
        self.assertEqual(mold["schema"], "halden-trail-mold/1")
        self.assertEqual(len(world.calls), 17)
        self.assertNotIn("discovered_statements", mold)
        self.assertEqual(set(mold["requirements"]["rules"]), {f"R{i}" for i in range(1, 13)})


if __name__ == "__main__":
    unittest.main()
