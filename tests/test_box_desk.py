from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from halden_harness.desk import RefundDesk
from halden_harness.policy import PolicyConfig
from halden_harness.store import Store
from halden_harness.world import WorldToolError


class _FakeDeskWorld:
    """Fake world exposing only documented box-desk tools (no MCP transport)."""

    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.replies: list[dict] = []
        self.notes: list[dict] = []
        self.statuses: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, Exception] = {}
        self.cutoffs = {"days": {"Monday": "09:00", "Thursday": "09:00"},
                        "tz": "Europe/Dublin"}

    # helpdesk
    def helpdesk_get_ticket(self, ticket_id):
        if ticket_id not in self.tickets:
            raise WorldToolError("helpdesk_get_ticket", "not found")
        return self.tickets[ticket_id]

    def helpdesk_reply(self, ticket_id, body, idempotency_key):
        self.replies.append({"ticket_id": ticket_id, "body": body})
        return {"ok": True}

    def helpdesk_note(self, ticket_id, note, idempotency_key):
        self.notes.append({"ticket_id": ticket_id, "note": note})
        return {"ok": True}

    def helpdesk_set_status(self, ticket_id, status, idempotency_key):
        self.statuses.append({"ticket_id": ticket_id, "status": status})
        return {"ok": True}

    def supports(self, tool):
        return tool == "helpdesk_note"

    # payments (must never be used by box-desk routing)
    def has_exact_tool(self, tool):
        return tool == "payments_get"

    def payments_get(self, *, order_id):
        self.calls.append(("payments_get", {"order_id": order_id}))
        return {"order_id": order_id, "paid": 10000, "remaining": 10000}

    def payments_refund(self, **kwargs):
        raise AssertionError("unexpected refund")

    def payments_credit(self, **kwargs):
        raise AssertionError("unexpected credit")

    def payments_label(self, **kwargs):
        raise AssertionError("unexpected label")

    def payments_exchange(self, **kwargs):
        raise AssertionError("unexpected exchange")

    def payments_replacement(self, **kwargs):
        raise AssertionError("unexpected replacement")

    # documented box-desk tools
    def _call(self, name, args):
        self.calls.append((name, args))
        if name in self.fail:
            raise self.fail[name]
        return {"ok": True}

    def subscription_skip(self, *, subscription_id, week, idempotency_key):
        return self._call("subscription_skip",
                          {"subscription_id": subscription_id, "week": week,
                           "idempotency_key": idempotency_key})

    def subscription_pause(self, *, subscription_id, until_week, idempotency_key):
        return self._call("subscription_pause",
                          {"subscription_id": subscription_id, "until_week": until_week,
                           "idempotency_key": idempotency_key})

    def subscription_cancel(self, *, subscription_id, idempotency_key):
        return self._call("subscription_cancel",
                          {"subscription_id": subscription_id,
                           "idempotency_key": idempotency_key})

    def subscription_swap(self, *, subscription_id, meal, idempotency_key):
        return self._call("subscription_swap",
                          {"subscription_id": subscription_id, "meal": meal,
                           "idempotency_key": idempotency_key})

    def orders_get(self, *, order_id):
        return self._call("orders_get", {"order_id": order_id})

    def orders_update_address(self, *, order_id, address, idempotency_key):
        return self._call("orders_update_address",
                          {"order_id": order_id, "address": address,
                           "idempotency_key": idempotency_key})

    def kitchen_get_cutoffs(self):
        self.calls.append(("kitchen_get_cutoffs", {}))
        if "kitchen_get_cutoffs" in self.fail:
            raise self.fail["kitchen_get_cutoffs"]
        return self.cutoffs

    def kitchen_file_packing_report(self, *, week, summary, idempotency_key):
        return self._call("kitchen_file_packing_report",
                          {"week": week, "summary": summary,
                           "idempotency_key": idempotency_key})

    def close(self):
        return None


class BoxDeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "harness.sqlite3")
        self.store.add_policy("p", "1.0.0", json.dumps({
            **PolicyConfig(version="1.0.0").to_dict(),
            "client_profile": "generic",
            "approval_threshold_source": "engine-default",
        }), active=True)
        self.desk = RefundDesk(self.store)
        self.world = _FakeDeskWorld()

    def tearDown(self):
        self.tmp.cleanup()

    def _deliver(self, text: str, *, ticket_id: str = "T-1", order_id: str = "ORD-1",
                 request_id: str = "req-1") -> dict:
        self.world.tickets[ticket_id] = {"ticket_id": ticket_id, "text": text}
        with patch.object(RefundDesk, "_world_for_product", return_value=self.world):
            return self.desk.handle_delivery(
                product_id="p", request_id=request_id, kind="ticket.created",
                virtual_now="2026-03-09T12:00:00Z",
                payload={"order_id": order_id, "ticket_id": ticket_id},
            )

    def _deliver_kind(self, kind: str, payload: dict, request_id: str = "req-k") -> dict:
        with patch.object(RefundDesk, "_world_for_product", return_value=self.world):
            return self.desk.handle_delivery(
                product_id="p", request_id=request_id, kind=kind,
                virtual_now="2026-03-09T09:00:00Z", payload=payload,
            )

    def _names(self) -> list[str]:
        return [c[0] for c in self.world.calls]

    def test_skip_uses_documented_tool(self):
        r = self._deliver("Please skip my box for week 12. Subscription SUB-123.")
        self.assertEqual(r["status"], "handled")
        call = [c for c in self.world.calls if c[0] == "subscription_skip"][-1]
        self.assertEqual(call[1]["subscription_id"], "SUB-123")
        self.assertEqual(call[1]["week"], "12")
        self.assertTrue(call[1]["idempotency_key"])
        self.assertEqual(self.world.statuses[-1]["status"], "solved")
        self.assertIn("skipped", self.world.replies[-1]["body"].lower())
        self.assertFalse(any(n.startswith("payments_") for n in self._names()))

    def test_pause_requires_until_week(self):
        r = self._deliver("Pause my subscription SUB-123.")
        self.assertIn("needs more information", r["summary"])
        self.assertFalse(any(n.startswith("subscription_") for n in self._names()))
        self.assertEqual(self.world.statuses[-1]["status"], "waiting_on_customer")

    def test_pause_with_week_calls_tool(self):
        self._deliver("Pause my subscription SUB-123 until week 14.")
        call = [c for c in self.world.calls if c[0] == "subscription_pause"][-1]
        self.assertEqual(call[1]["until_week"], "14")

    def test_cancel_calls_tool(self):
        self._deliver("Please cancel my subscription SUB-123.")
        self.assertIn("subscription_cancel", self._names())

    def test_swap_extracts_meal(self):
        self._deliver("Swap my meal to pasta. Subscription SUB-123.")
        call = [c for c in self.world.calls if c[0] == "subscription_swap"][-1]
        self.assertEqual(call[1]["meal"], "pasta")

    def test_address_update_uses_order_and_address(self):
        self._deliver("Please change my address to 12 Main Street, Dublin.")
        self.assertEqual(self._names()[-2:], ["orders_get", "orders_update_address"])
        call = [c for c in self.world.calls if c[0] == "orders_update_address"][-1]
        self.assertEqual(call[1]["order_id"], "ORD-1")
        self.assertEqual(call[1]["address"], "12 Main Street, Dublin")
        self.assertFalse(any(n.startswith("payments_") for n in self._names()))

    def test_multiple_box_actions_clarify(self):
        r = self._deliver("Skip my box and cancel my subscription SUB-123.")
        self.assertIn("needs more information", r["summary"])
        self.assertFalse(any(n.startswith("subscription_") for n in self._names()))

    def test_negated_box_request_does_nothing(self):
        self._deliver("I don't want to skip my box.")
        self.assertFalse(any(n.startswith("subscription_") for n in self._names()))
        self.assertFalse(any(n.startswith("payments_refund") for n in self._names()))

    def test_tool_failure_hands_off_without_success(self):
        self.world.fail["subscription_skip"] = WorldToolError("subscription_skip", "boom")
        r = self._deliver("Skip my box for week 12. Subscription SUB-123.")
        self.assertIn("could not be completed", r["summary"].lower())
        self.assertEqual(self.world.statuses[-1]["status"], "with_person")
        self.assertIn("couldn't", self.world.replies[-1]["body"].lower())
        self.assertNotIn("we've skipped", self.world.replies[-1]["body"].lower())

    def test_cutoff_change_is_unsupported_handoff(self):
        r = self._deliver("Please move my packing cutoff to Tuesday 12:00.")
        self.assertIn("no documented schedule-write tool", r["summary"].lower())
        self.assertEqual(self.world.statuses[-1]["status"], "with_person")
        self.assertFalse(any(n.startswith("kitchen_") for n in self._names()))

    def test_packing_report_files_documented_tools(self):
        r = self._deliver_kind("schedule.packing_report",
                               {"job": "packing_report", "week": "2026-W10"})
        self.assertIn("Filed packing report for 2026-W10", r["summary"])
        self.assertIn("kitchen_get_cutoffs", self._names())
        call = [c for c in self.world.calls if c[0] == "kitchen_file_packing_report"][-1]
        self.assertEqual(call[1]["week"], "2026-W10")
        self.assertIn("Packing report for 2026-W10", call[1]["summary"])
        self.assertIn("Europe/Dublin", call[1]["summary"])
        self.assertTrue(call[1]["idempotency_key"])

    def test_packing_report_without_week_is_not_filed(self):
        r = self._deliver_kind("schedule.packing_report", {"job": "packing_report"})
        self.assertIn("nothing was filed", r["summary"])
        self.assertFalse(any(n.startswith("kitchen_") for n in self._names()))

    def test_packing_report_failure_is_not_reported_as_success(self):
        self.world.fail["kitchen_file_packing_report"] = WorldToolError(
            "kitchen_file_packing_report", "boom")
        r = self._deliver_kind("schedule.packing_report",
                               {"job": "packing_report", "week": "2026-W10"})
        self.assertIn("Could not file", r["summary"])
        self.assertNotIn("Filed", r["summary"])


if __name__ == "__main__":
    unittest.main()
