from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from halden_harness.__main__ import build_app, main
from halden_harness.config import Settings
from halden_harness.desk import RefundDesk, _structure_summary
from halden_harness.mcp_client import ToolCallResult
from halden_harness.orchestrator import Orchestrator
from halden_harness.store import Store
from halden_harness.world import (
    DIAGNOSTIC_READ_ONLY_ACTUAL_TOOLS, DIAGNOSTIC_READ_ONLY_TOOLS, WorldClient,
    WorldDiagnosticBlocked,
)

from .fixture import HarnessFixture

MUTATING_TOOLS = [
    "payments_refund", "payments_credit", "payments_exchange", "payments_replacement",
    "payments_label", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status",
    "helpdesk_merge", "subscription_skip", "subscription_pause", "subscription_cancel",
    "subscription_swap", "orders_update_address", "kitchen_file_packing_report",
    "teamchat_request_approval", "teamchat_post", "practice_reset",
    "mark_build_complete", "report_change_live",
]


class _FakeMcp:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self):
        return []

    def call_tool(self, name, arguments=None, *, timeout=None, retry_transient=True,
                  max_attempts=4):
        self.calls.append((name, arguments or {}))
        return ToolCallResult({}, False, {"ok": True}, "")


class DiagnosticWorldTests(unittest.TestCase):
    def _client(self, diagnostic: bool) -> WorldClient:
        client = WorldClient("http://unused.invalid/mcp", "token", diagnostic=diagnostic)
        client._mcp = _FakeMcp()
        names = DIAGNOSTIC_READ_ONLY_TOOLS | frozenset(MUTATING_TOOLS)
        client._tools = {name: {"name": name,
                                "inputSchema": {"type": "object", "properties": {}}}
                         for name in names}
        return client

    def test_every_mutating_tool_is_blocked_before_dispatch(self):
        client = self._client(True)
        for tool in MUTATING_TOOLS:
            with self.assertRaises(WorldDiagnosticBlocked, msg=tool):
                client._call(tool, {})
        self.assertEqual(client._mcp.calls, [])

    def test_unknown_tool_fails_closed(self):
        client = self._client(True)
        with self.assertRaises(WorldDiagnosticBlocked):
            client._call("mystery_tool", {})
        self.assertEqual(client._mcp.calls, [])

    def test_read_only_tools_still_dispatch(self):
        client = self._client(True)
        for tool in sorted(DIAGNOSTIC_READ_ONLY_TOOLS):
            self.assertEqual(client._call(tool, {}), {"ok": True}, tool)
        self.assertEqual(len(client._mcp.calls), len(DIAGNOSTIC_READ_ONLY_TOOLS))

    def test_normal_mode_still_dispatches_mutations(self):
        client = self._client(False)
        self.assertEqual(client._call("payments_refund", {"amount": 1}), {"ok": True})
        self.assertEqual(client._mcp.calls[0][0], "payments_refund")

    def test_every_allowed_canonical_tool_resolves_to_an_allowed_actual_tool(self):
        client = self._client(True)
        for tool in sorted(DIAGNOSTIC_READ_ONLY_TOOLS):
            actual = client._resolve_tool(tool)
            self.assertIn(actual, DIAGNOSTIC_READ_ONLY_ACTUAL_TOOLS, tool)
            self.assertEqual(client._call(tool, {}), {"ok": True}, tool)

    def test_payments_fallbacks_stay_read_only(self):
        client = WorldClient("http://unused.invalid/mcp", "token", diagnostic=True)
        client._mcp = _FakeMcp()
        client._tools = {"payments_get": {"name": "payments_get",
                                          "inputSchema": {"type": "object", "properties": {}}}}
        self.assertEqual(client._call("payments_get_order", {}), {"ok": True})
        self.assertEqual(client._mcp.calls[-1][0], "payments_get")
        self.assertEqual(client._call("payments_find_orders", {}), {"ok": True})
        self.assertEqual(client._mcp.calls[-1][0], "payments_get")

    def test_allowed_canonical_resolving_to_mutating_tool_is_blocked(self):
        client = self._client(True)
        with patch.object(WorldClient, "_resolve_tool", return_value="payments_refund"):
            with self.assertRaises(WorldDiagnosticBlocked):
                client._call("payments_get", {})
        self.assertEqual(client._mcp.calls, [])

    def test_unresolvable_actual_tool_is_blocked(self):
        client = WorldClient("http://unused.invalid/mcp", "token", diagnostic=True)
        client._mcp = _FakeMcp()
        client._tools = {}
        with self.assertRaises(WorldDiagnosticBlocked):
            client._call("payments_get", {})
        self.assertEqual(client._mcp.calls, [])


class DiagnosticDeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "harness.sqlite3")
        self.desk = RefundDesk(self.store, diagnostic=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _blocked_world(self) -> WorldClient:
        client = WorldClient("http://unused.invalid/mcp", "token", diagnostic=True)
        client._mcp = _FakeMcp()
        client._tools = {
            name: {"name": name, "inputSchema": {"type": "object", "properties": {}}}
            for name in ("payments_refund", "payments_label")
        }
        return client

    def test_blocked_money_leaves_no_completed_action_or_approval(self):
        world = self._blocked_world()
        ctx = {"product_id": "p", "order_id": "o", "line_id": "L1", "ticket_id": "t",
               "action_type": "refund", "amount": "20.00", "rules": [],
               "label_fee": "0", "free_label": True, "shipping_refund": "0",
               "policy_version": "1.0.0"}
        with self.assertRaises(WorldDiagnosticBlocked):
            self.desk._finalize_money(world, ctx, approval_used=False)
        self.assertEqual(
            self.store.query_all("SELECT * FROM financial_actions WHERE status='completed'"), [])
        self.assertEqual(self.store.query_all("SELECT * FROM approvals"), [])
        self.assertEqual(world._mcp.calls, [])

    def test_shape_log_is_structure_only(self):
        payload = {"ticket": {"text": "CUSTOMER-SECRET",
                              "customer": {"email": "secret@example.com"}},
                   "items": [{"address": "1 Secret Street"}]}
        self.desk._log_shape("helpdesk_get_ticket", payload)
        row = self.store.query_one(
            "SELECT data_json FROM audit WHERE event='diagnostic_shape'")
        self.assertIsNotNone(row)
        for secret in ("CUSTOMER-SECRET", "secret@example.com", "1 Secret Street"):
            self.assertNotIn(secret, row["data_json"])
        self.assertIn("ticket", row["data_json"])
        self.assertIn("items", row["data_json"])

    def test_shape_log_is_bounded_for_deep_and_wide_payloads(self):
        huge = {f"k{i}": {f"n{j}": {"x": "SECRET"} for j in range(20)} for i in range(20)}
        summary = _structure_summary(huge)
        dumped = json.dumps(summary)
        self.assertLess(len(dumped), 50000)
        self.assertNotIn("SECRET", dumped)
        self.assertIn("truncated", dumped)

    def test_shape_log_handles_malformed_payloads(self):
        for value in (None, 42, "SECRET-TEXT", b"bytes", [1, 2, 3], {"a": None}):
            dumped = json.dumps(_structure_summary(value))
            self.assertNotIn("SECRET-TEXT", dumped)

    def test_shape_log_only_in_diagnostic_mode(self):
        normal = RefundDesk(self.store)
        normal._log_shape("helpdesk_get_ticket", {"text": "x"})
        self.assertIsNone(self.store.query_one(
            "SELECT 1 FROM audit WHERE event='diagnostic_shape'"))

    def test_diagnostic_blocks_financial_action_before_ledger(self):
        with self.assertRaises(WorldDiagnosticBlocked):
            self.desk._do_action(None, action_key="a", product_id="p", order_id="o",
                                 ticket_id="t", action_type="refund",
                                 amount=Decimal("1"), idempotency_key="k",
                                 fn=lambda: None)
        self.assertEqual(self.store.query_all("SELECT * FROM financial_actions"), [])
        self.assertIsNotNone(self.store.query_one(
            "SELECT 1 FROM audit WHERE event='diagnostic_action_blocked'"))


class DiagnosticLocationTests(unittest.TestCase):
    def test_diagnostic_uses_separate_database_and_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            settings = Settings(relay_url="", relay_key="", data_dir=base / "data",
                                artifacts_dir=base / "artifacts", host="127.0.0.1", port=8765)
            store, orch, _ = build_app(settings, diagnostic=True)
            try:
                self.assertEqual(store.db_path.name, "diagnostic.sqlite3")
                self.assertEqual(orch.artifacts_dir, base / "artifacts" / "diagnostic")
                self.assertFalse((base / "data" / "harness.sqlite3").exists())
            finally:
                orch.stop()


class DiagnosticBuildTests(unittest.TestCase):
    def setUp(self):
        self.fx = HarnessFixture().start()

    def tearDown(self):
        self.fx.stop()

    def test_diagnostic_build_stops_before_activation_and_redacts_artifacts(self):
        diag = Orchestrator(self.fx.store, self.fx.artifacts_dir, diagnostic=True)
        try:
            self.fx.store.create_order({
                "order_id": "diag-order-1", "run_id": "run-diag", "kind": "new_product",
                "product_id": "diag-order-1", "client_name": "Halden Trail",
                "request_text": "We sell outdoor gear and need returns help.",
                "world": self.fx.world_config, "virtual_now": "2026-12-14T09:00:00Z",
            }, {"accepted": True})
            diag._process_new_order("diag-order-1")
        finally:
            diag.stop()

        row = self.fx.store.get_order("diag-order-1")
        self.assertEqual(row["stage"], "diagnostic_stop")
        self.assertIsNone(self.fx.store.active_policy("diag-order-1"))
        self.assertEqual(self.fx.world_state.releases, [])
        self.assertIsNotNone(self.fx.store.query_one(
            "SELECT 1 FROM audit WHERE event='diagnostic_build_stopped'"))

        dumped_view = (self.fx.artifacts_dir / "views" / "diag-order-1.json").read_text(
            encoding="utf-8")
        self.assertNotIn("Halden Trail", dumped_view)
        self.assertIn("keys", dumped_view)

        mold_file = next((self.fx.artifacts_dir / "molds" / "diag-order-1").glob("*.json"))
        mold = json.loads(mold_file.read_text(encoding="utf-8"))
        self.assertEqual(mold["request_summary"], "")
        self.assertTrue(all(q["reply"] == "[redacted]" for q in mold["qa"]))

        conv = (self.fx.artifacts_dir / "conversations" / "diag-order-1.json").read_text(
            encoding="utf-8")
        self.assertNotIn("Halden Trail Support", conv)
        self.assertIn("[redacted]", conv)


class DiagnosticCliTests(unittest.TestCase):
    def test_diagnostic_cannot_approve_or_reject_rules(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "HARNESS_ENV_FILE": str(Path(tmp) / "nonexistent.env"),
                "HARNESS_DATA_DIR": str(Path(tmp) / "data"),
                "HARNESS_ARTIFACTS_DIR": str(Path(tmp) / "artifacts"),
        }, clear=False):
            for action in ("approve", "reject"):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(["--diagnostic", "--review", action, "--order", "x"])
                self.assertEqual(code, 2, action)
                self.assertIn("cannot approve", out.getvalue(), action)


class DiagnosticDatabasePrivacyTests(unittest.TestCase):
    SECRETS = ("FACTORY-TOKEN-SECRET", "APP-TOKEN-SECRET", "WEBHOOK-SECRET",
               "CUSTOMER-TEXT-SECRET", "TICKET-SECRET", "SUBJECT-SECRET",
               "CONV-REPLY-SECRET", "TASK-SECRET", "OFFER-SECRET", "EXCEPTION-SECRET")

    def _write_records(self, store: Store) -> None:
        store.create_order({
            "order_id": "o1", "run_id": "r1", "kind": "new_product", "product_id": "p1",
            "client_name": "Acme", "request_text": "CUSTOMER-TEXT-SECRET",
            "world": {"mcp_url": "http://x", "factory_token": "FACTORY-TOKEN-SECRET",
                      "app_token": "APP-TOKEN-SECRET", "webhook_secret": "WEBHOOK-SECRET"},
            "virtual_now": "2026-01-01T00:00:00Z",
        }, {"accepted": True})
        store.save_delivery("req-1", "p1", "ticket.created", "2026-01-01T00:00:00Z",
                            {"text": "TICKET-SECRET"},
                            {"request_id": "req-1", "status": "handled",
                             "served_by_version": "1.0.0",
                             "summary": "TICKET-SECRET summary"})
        store.record_webhook("wh-1", "approval.decided", "approval.decided:ap_1:approved",
                             {"type": "approval.decided",
                              "data": {"subject": "SUBJECT-SECRET", "approval_id": "ap_1"}})
        store.add_conversation("o1", "roisin", "Róisín", "CONV-QUESTION-SECRET",
                               "CONV-REPLY-SECRET")
        store.save_pending_task("task-1", "retry_ticket",
                                {"ticket_id": "T-1", "text": "TASK-SECRET"})
        store.save_offer("offer-1", {"type": "late_offer", "order_id": "OFFER-SECRET"})
        store.audit("note_failed", {"error": "EXCEPTION-SECRET", "request_id": "req-1"})

    def test_diagnostic_database_contains_no_synthetic_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "diagnostic.sqlite3"
            store = Store(db, diagnostic=True)
            self._write_records(store)

            dumped = []
            for table in ("orders", "deliveries", "webhooks", "conversations",
                          "pending_tasks", "offers", "audit"):
                for row in store.query_all(f"SELECT * FROM {table}"):
                    dumped.append(json.dumps(dict(row), default=str))
            text = "\n".join(dumped)
            for secret in self.SECRETS:
                self.assertNotIn(secret, text, secret)
            self.assertIn("[redacted]", text)
            # Safe metadata survives.
            audit = store.query_one("SELECT data_json FROM audit WHERE event='note_failed'")
            self.assertIn("req-1", audit["data_json"])
            # A structure-only audit is not redacted away.
            store.audit("diagnostic_shape", {"surface": "helpdesk_get_ticket",
                                             "structure": {"type": "dict", "keys": ["text"]}})
            shape = json.loads(store.query_one(
                "SELECT data_json FROM audit WHERE event='diagnostic_shape'")["data_json"])
            self.assertEqual(shape["structure"]["keys"], ["text"])

    def test_world_config_is_available_in_memory_but_not_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "diagnostic.sqlite3", diagnostic=True)
            self._write_records(store)
            live = json.loads(store.get_order("o1")["world_json"])
            self.assertEqual(live["factory_token"], "FACTORY-TOKEN-SECRET")
            stored = store.query_one("SELECT world_json FROM orders WHERE order_id='o1'")
            self.assertNotIn("FACTORY-TOKEN-SECRET", stored["world_json"])

    def test_normal_mode_still_persists_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "harness.sqlite3")
            self._write_records(store)
            order = store.query_one("SELECT request_text, world_json FROM orders WHERE order_id='o1'")
            self.assertEqual(order["request_text"], "CUSTOMER-TEXT-SECRET")
            self.assertIn("FACTORY-TOKEN-SECRET", order["world_json"])
            conv = store.query_one("SELECT reply FROM conversations")
            self.assertEqual(conv["reply"], "CONV-REPLY-SECRET")


if __name__ == "__main__":
    unittest.main()
