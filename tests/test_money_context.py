from __future__ import annotations

import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from halden_harness.desk import (
    FinancialActionConflict, RefundDesk, _approval_amount_matches,
)
from halden_harness.store import Store
from halden_harness.util import fmt_amount, fmt_money, money, stable_key


class CurrencyFormatTests(unittest.TestCase):
    def test_known_currencies(self):
        self.assertEqual(fmt_amount(Decimal("12.5"), "EUR"), "\u20ac12.50")
        self.assertEqual(fmt_amount(Decimal("12.5"), "USD"), "$12.50")
        self.assertEqual(fmt_amount(Decimal("12.5"), "GBP"), "\u00a312.50")

    def test_unknown_currency_never_defaults_to_dollars(self):
        self.assertEqual(fmt_amount(Decimal("12.5"), ""), "12.50")
        self.assertEqual(fmt_amount(Decimal("12.5"), "XYZ"), "12.50")
        self.assertEqual(fmt_amount(Decimal("12.5"), None), "12.50")

    def test_halden_dollar_formatting_is_unchanged(self):
        self.assertEqual(fmt_money(Decimal("172")), "$172.00")


class ApprovalAmountParsingTests(unittest.TestCase):
    def test_supported_shapes(self):
        eur = {"currency": "EUR", "amount_minor": 2500}
        self.assertTrue(_approval_amount_matches("\u20ac25.00", money("25"), eur))
        self.assertTrue(_approval_amount_matches("25.00", money("25"), eur, "EUR"))
        self.assertTrue(_approval_amount_matches("$25.00", money("25"), {"currency": "USD"}))
        self.assertTrue(_approval_amount_matches("1,234.50", money("1234.50"), {"currency": "USD"}))
        self.assertTrue(_approval_amount_matches(41200, money("412"), {"amount_minor": 41200}))

    def test_conflicts_and_malformed_values_are_rejected(self):
        eur = {"currency": "EUR", "amount_minor": 2500}
        self.assertFalse(_approval_amount_matches("$25.00", money("25"), eur))
        self.assertFalse(_approval_amount_matches("\u20ac25.00", money("25"), eur, "USD"))
        for raw in ("\u20ac-25.00", "-25.00", "25,00", "\u00a525.00", "\u20ac", "25.00.00",
                    "(25.00)"):
            self.assertFalse(_approval_amount_matches(raw, money("25"), eur), raw)
        # An integer carrying an explicit symbol does not establish units.
        self.assertFalse(_approval_amount_matches("\u20ac2500", money("25"), eur))

    def test_legacy_integer_heuristic_is_isolated_to_non_client_rules(self):
        eur_rule = {"currency": "EUR", "amount_minor": 2500,
                    "client_rule_id": "missing-item-approval"}
        # Unmarked integers are unit-ambiguous: fail closed for client rules.
        self.assertFalse(_approval_amount_matches(2500, money("25"), eur_rule))
        self.assertFalse(_approval_amount_matches(25, money("25"), eur_rule))
        # Explicitly established major units are supported.
        self.assertTrue(_approval_amount_matches("25.00", money("25"), eur_rule))
        self.assertTrue(_approval_amount_matches("\u20ac25.00", money("25"), eur_rule))
        self.assertTrue(_approval_amount_matches("25.00 EUR", money("25"), eur_rule))
        # Missing or conflicting currency metadata fails closed.
        self.assertFalse(_approval_amount_matches(None, money("25"), eur_rule))
        self.assertFalse(_approval_amount_matches("\u20ac25.00", money("25"), eur_rule, "USD"))
        self.assertFalse(_approval_amount_matches("$25.00", money("25"), eur_rule))
        # Halden keeps the legacy heuristic where no client rule is involved.
        self.assertTrue(_approval_amount_matches(2500, money("25"), {"amount_minor": 2500}))

    def test_amount_mismatch(self):
        self.assertFalse(_approval_amount_matches("26.00", money("25"), {"currency": "EUR"}))


class ActionIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "harness.sqlite3"
        self.store = Store(self.db)
        self.desk = RefundDesk(self.store)
        self.calls: list[tuple[str, str]] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _act(self, amount: str, idem: str, *, key: str = "action-1",
             desk: RefundDesk | None = None, action_type: str = "refund",
             claim_key: str = ""):
        target = desk or self.desk
        return target._do_action(
            None, action_key=key, product_id="p", order_id="o", ticket_id="t",
            action_type=action_type, amount=Decimal(amount), idempotency_key=idem,
            claim_key=claim_key,
            fn=lambda: self.calls.append((amount, idem)) or {"amount": amount},
        )

    def test_same_amount_and_key_are_idempotent(self):
        first, executed = self._act("20.00", "idem-a")
        self.assertTrue(executed)
        second, executed_again = self._act("20.00", "idem-a")
        self.assertFalse(executed_again)
        self.assertEqual(first, second)
        self.assertEqual(len(self.calls), 1)

    def test_different_amount_same_action_is_a_conflict(self):
        self._act("20.00", "idem-a")
        with self.assertRaises(FinancialActionConflict):
            self._act("30.00", "idem-a")
        self.assertEqual(len(self.calls), 1)
        audit = self.store.query_one(
            "SELECT data_json FROM audit WHERE event='financial_action_conflict'")
        self.assertIsNotNone(audit)
        self.assertIn("30.00", audit["data_json"])

    def test_different_currency_key_is_a_conflict(self):
        # Currency is part of the repeat key, never a new action.
        self._act("20.00", "idem-USD")
        with self.assertRaises(FinancialActionConflict):
            self._act("20.00", "idem-EUR")
        self.assertEqual(len(self.calls), 1)

    def test_refund_then_credit_conflicts(self):
        self._act("20.00", "idem-r", action_type="refund", key="action-refund",
                  claim_key="claim-1")
        with self.assertRaises(FinancialActionConflict):
            self._act("20.00", "idem-c", action_type="credit", key="action-credit",
                      claim_key="claim-1")
        self.assertEqual(len(self.calls), 1)

    def test_credit_then_refund_conflicts(self):
        self._act("20.00", "idem-c", action_type="credit", key="action-credit",
                  claim_key="claim-1")
        with self.assertRaises(FinancialActionConflict):
            self._act("20.00", "idem-r", action_type="refund", key="action-refund",
                      claim_key="claim-1")
        self.assertEqual(len(self.calls), 1)

    def test_concurrent_conflicting_actions_execute_once(self):
        barrier = threading.Barrier(2)
        calls: list[str] = []
        lock = threading.Lock()
        # Two independent Store instances on one database exercise the DB-level
        # gate rather than a single in-process lock.
        desks = [RefundDesk(Store(self.db)), RefundDesk(Store(self.db))]
        outcomes: list[str] = []

        def worker(desk: RefundDesk, action_type: str) -> None:
            barrier.wait(timeout=5)
            try:
                def fn():
                    with lock:
                        calls.append(action_type)
                    return {"ok": action_type}
                desk._do_action(None, action_key=f"action-{action_type}", product_id="p",
                                order_id="o", ticket_id="t", action_type=action_type,
                                amount=Decimal("20.00"), idempotency_key=f"idem-{action_type}",
                                claim_key="shared-claim", fn=fn)
                outcomes.append("ok")
            except FinancialActionConflict:
                outcomes.append("conflict")

        threads = [threading.Thread(target=worker, args=(desks[i], kind))
                   for i, kind in enumerate(("refund", "credit"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(outcomes), ["conflict", "ok"])
        self.assertEqual(len(calls), 1)

    def test_concurrent_identical_retries_are_idempotent(self):
        barrier = threading.Barrier(2)
        effects: list[str] = []
        lock = threading.Lock()
        desks = [RefundDesk(Store(self.db)), RefundDesk(Store(self.db))]
        results: list[dict] = []

        def fn():
            # The world is repeat-safe by idempotency key.
            with lock:
                if "idem-same" not in effects:
                    effects.append("idem-same")
            return {"ok": True}

        def worker(desk: RefundDesk) -> None:
            barrier.wait(timeout=5)
            res, _ = desk._do_action(None, action_key="action-same", product_id="p",
                                    order_id="o", ticket_id="t", action_type="refund",
                                    amount=Decimal("20.00"), idempotency_key="idem-same",
                                    claim_key="claim-same", fn=fn)
            results.append(res)

        threads = [threading.Thread(target=worker, args=(desk,)) for desk in desks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(effects, ["idem-same"])
        self.assertEqual(results, [{"ok": True}, {"ok": True}])

    def test_claim_conflict_after_restart(self):
        self._act("20.00", "idem-r", action_type="refund", key="action-refund",
                  claim_key="claim-1")
        reopened = RefundDesk(Store(self.db))
        with self.assertRaises(FinancialActionConflict):
            reopened._do_action(None, action_key="action-credit", product_id="p", order_id="o",
                                ticket_id="t", action_type="credit", amount=Decimal("20.00"),
                                idempotency_key="idem-c", claim_key="claim-1",
                                fn=lambda: self.calls.append(("credit", "idem-c")))
        self.assertEqual(len(self.calls), 1)

    def test_legacy_cross_action_row_still_blocks(self):
        refund_key = stable_key("action", "refund", "p", "t", "L1")
        credit_key = stable_key("action", "credit", "p", "t", "L1")
        self.store.begin_action(refund_key, "p", "o", "t", "refund", "20.00", "old-key")
        self.store.finish_action(refund_key, "completed", {"ok": True})
        with self.assertRaises(FinancialActionConflict):
            self.desk._do_action(None, action_key=credit_key, product_id="p", order_id="o",
                                 ticket_id="t", action_type="credit", amount=Decimal("20.00"),
                                 idempotency_key="idem-c", claim_key="claim-new",
                                 fn=lambda: self.calls.append(("credit", "idem-c")))
        self.assertEqual(self.calls, [])

    def test_separate_lines_are_separate_business_actions(self):
        self._act("20.00", "idem-r", action_type="refund",
                  key=stable_key("action", "refund", "p", "t", "L1"),
                  claim_key=stable_key("money_business", "p", "t", "L1"))
        self._act("20.00", "idem-c", action_type="credit",
                  key=stable_key("action", "credit", "p", "t", "L2"),
                  claim_key=stable_key("money_business", "p", "t", "L2"))
        self.assertEqual(len(self.calls), 2)

    def test_legacy_row_without_currency_is_conservative(self):
        self.store.begin_action("legacy", "p", "o", "t", "refund", "20.00", "old-key")
        self.store.finish_action("legacy", "completed", {"amount": "20.00"})
        result, executed = self._act("20.00", "old-key", key="legacy")
        self.assertFalse(executed)
        self.assertEqual(result, {"amount": "20.00"})
        with self.assertRaises(FinancialActionConflict):
            self._act("30.00", "old-key", key="legacy")
        self.assertEqual(len(self.calls), 0)

    def test_conflict_survives_restart(self):
        self._act("20.00", "idem-a")
        reopened = RefundDesk(Store(self.db))
        with self.assertRaises(FinancialActionConflict):
            self._act("30.00", "idem-a", desk=reopened)
        self.assertEqual(len(self.calls), 1)


class FinancialClaimLifecycleTests(unittest.TestCase):
    """Crash windows for the claim -> world -> ledger sequence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "harness.sqlite3"
        self.store = Store(self.db)
        self.desk = RefundDesk(self.store)
        self.calls: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def _act(self, *, key="action-a", action_type="refund", amount="20.00", idem="idem-a",
             claim="claim-a", fn=None):
        return self.desk._do_action(
            None, action_key=key, product_id="p", order_id="o", ticket_id="t",
            action_type=action_type, amount=Decimal(amount), idempotency_key=idem,
            claim_key=claim,
            fn=fn or (lambda: self.calls.append(idem) or {"ok": True}),
        )

    def test_claim_without_world_call_blocks_conflict_but_allows_same_action(self):
        self.assertEqual(self.store.claim_financial_action("claim-x", "action-a", "refund"),
                         "claimed")
        with self.assertRaises(FinancialActionConflict):
            self._act(key="action-b", action_type="credit", idem="idem-b", claim="claim-x")
        self.assertEqual(self.calls, [])
        _, executed = self._act(key="action-a", claim="claim-x")
        self.assertTrue(executed)
        self.assertEqual(self.calls, ["idem-a"])

    def test_world_success_then_ledger_failure_retries_the_same_key(self):
        with patch.object(self.store, "finish_action", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                self._act(fn=lambda: self.calls.append("idem-a") or {"ok": True})
        self.assertEqual(self.calls, ["idem-a"])
        row = self.store.query_one(
            "SELECT status FROM financial_actions WHERE action_key='action-a'")
        self.assertEqual(row["status"], "pending")
        with self.assertRaises(FinancialActionConflict):
            self._act(key="action-b", action_type="credit", idem="idem-b", claim="claim-a")
        self.assertEqual(self.calls, ["idem-a"])
        replayed: list[str] = []
        _, executed = self._act(fn=lambda: replayed.append("idem-a") or {"ok": True})
        self.assertTrue(executed)
        self.assertEqual(replayed, ["idem-a"])
        row = self.store.query_one(
            "SELECT status FROM financial_actions WHERE action_key='action-a'")
        self.assertEqual(row["status"], "completed")

    def test_same_action_retry_after_restart_returns_recorded_result(self):
        self._act()
        reopened = RefundDesk(Store(self.db))
        res, executed = reopened._do_action(
            None, action_key="action-a", product_id="p", order_id="o", ticket_id="t",
            action_type="refund", amount=Decimal("20.00"), idempotency_key="idem-a",
            claim_key="claim-a", fn=lambda: self.calls.append("second"),
        )
        self.assertFalse(executed)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.calls, ["idem-a"])

    def test_claim_failure_prevents_world_call(self):
        with patch.object(self.store, "claim_financial_action",
                          side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                self._act()
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.store.query_one("SELECT 1 FROM financial_actions"))

    def test_schema_bootstrap_adds_claims_table_to_existing_database(self):
        self.store.execute("DROP TABLE financial_claims")
        reopened = Store(self.db)
        self.assertEqual(reopened.claim_financial_action("claim-z", "action-z", "refund"),
                         "claimed")
        self.assertEqual(reopened.claim_financial_action("claim-z", "action-z", "refund"),
                         "same")
        self.assertEqual(reopened.claim_financial_action("claim-z", "action-y", "credit"),
                         "conflict")


if __name__ == "__main__":
    unittest.main()
