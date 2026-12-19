from __future__ import annotations

import io
import json
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from halden_harness.relay import (
    RelayAuthError, RelayClient, RelayError, RelayRunner, _parse_inbox_payload,
)
from halden_harness.world import WorldClient, WorldTransientError

from .fixture import HarnessFixture


class _AuthFailHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or "0")
        if n:
            self.rfile.read(n)
        self.send_response(401)
        self.send_header("Content-Length", "0")
        self.end_headers()


class RelayProtocolTests(unittest.TestCase):
    def test_inbox_offer_until_ack_and_wait_clamped_and_auth_header(self):
        fx = HarnessFixture().start()
        try:
            mid = fx.relay_state.enqueue_call("describe", {})
            item = fx.relay.inbox_next(99)
            self.assertEqual(item["message_id"], mid)
            args = [c for c in fx.relay_state.calls if c["tool"] == "endpoint_inbox_next"][-1]["args"]
            self.assertEqual(args["wait_s"], 25)
            # Not acked -> same item is offered again with the same message_id.
            item2 = fx.relay.inbox_next(-7)
            self.assertEqual(item2["message_id"], mid)
            args2 = [c for c in fx.relay_state.calls if c["tool"] == "endpoint_inbox_next"][-1]["args"]
            self.assertEqual(args2["wait_s"], 0)
            # Ack claims it, then there is nothing else in the inbox.
            fx.relay.ack(mid)
            self.assertIn(mid, fx.relay_state.acked)
            self.assertIsNone(fx.relay.inbox_next(0))
            # Reply carries output for message_id; empty inbox item returns None.
            fx.relay.reply(mid, {"contract_version": "1"})
            self.assertEqual(fx.relay_state.replies[mid]["output"], {"contract_version": "1"})
            self.assertIsNone(fx.relay_state.replies[mid]["error"])
            self.assertIn("swrelay.v1.test-key", fx.relay_state.auth_tokens)
        finally:
            fx.stop()

    def test_runner_acks_before_reply_and_errors_are_reported(self):
        fx = HarnessFixture().start()
        try:
            mid = fx.relay_state.enqueue_call("no_such_tool", {})
            rep = fx.pump_reply(mid)
            self.assertIn("invalid request", rep["error"])
            names = [c["tool"] for c in fx.relay_state.calls]
            i_next = names.index("endpoint_inbox_next")
            i_ack = names.index("endpoint_inbox_ack")
            i_reply = names.index("endpoint_reply")
            self.assertLess(i_next, i_ack)
            self.assertLess(i_ack, i_reply)
            self.assertIn(mid, fx.relay_state.acked)
        finally:
            fx.stop()

    def test_unrecognised_inbox_payload_is_error_not_empty(self):
        with self.assertRaises(RelayError) as cm:
            _parse_inbox_payload({"request": {"token": "SECRET-VALUE"}})
        msg = str(cm.exception)
        self.assertIn("object keys", msg)
        self.assertIn("request", msg)
        self.assertNotIn("SECRET-VALUE", msg)
        with self.assertRaises(RelayError):
            _parse_inbox_payload("not json and not an empty inbox")

    def test_empty_inbox_envelopes_are_empty(self):
        for payload in (None, "", {}, [], {"item": None}, {"ok": True, "item": None},
                        {"messages": []}, {"items": []}, {"data": {}}, {"message": None}):
            self.assertIsNone(_parse_inbox_payload(payload), payload)
        item = _parse_inbox_payload('{"message_id": "m1", "kind": "call"}')
        self.assertEqual(item["message_id"], "m1")

    def test_item_without_message_id_is_audited(self):
        fx = HarnessFixture().start()
        try:
            with patch.object(fx.relay, "inbox_next",
                              side_effect=[{"kind": "health"}, None]):
                self.assertFalse(fx.runner.run_once(wait_s=0))
                self.assertFalse(fx.runner.run_once(wait_s=0))
            row = fx.store.query_one(
                "SELECT data_json FROM audit WHERE event='relay_item_without_id'")
            self.assertIsNotNone(row)
            self.assertIn('"kind": "health"', row["data_json"])
        finally:
            fx.stop()

    def test_contract_validation_error_is_audited(self):
        fx = HarnessFixture().start()
        try:
            mid = fx.relay_state.enqueue_call("submit_order", {})
            rep = fx.pump_reply(mid)
            self.assertIn("invalid request", rep["error"])
            row = fx.store.query_one(
                "SELECT data_json FROM audit WHERE event='relay_call_rejected'")
            self.assertIsNotNone(row)
            self.assertIn("submit_order", row["data_json"])
        finally:
            fx.stop()

    def test_poll_failure_warns_and_recovers(self):
        fx = HarnessFixture().start()
        try:
            mid = fx.relay_state.enqueue_health()
            calls = {"n": 0}

            def fake_inbox(wait_s=20):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise RelayError(
                        f"network error calling MCP server: getaddrinfo failed {fx.relay.key}")
                if calls["n"] == 3:
                    return {"message_id": mid, "kind": "health"}
                fx.runner.stop()
                return None

            buf = io.StringIO()
            with patch.object(fx.relay, "inbox_next", fake_inbox), redirect_stderr(buf):
                fx.runner.run_forever()
            rep = fx.relay_state.wait_reply(mid, timeout=5)
            self.assertTrue(rep["output"]["ok"])
            n_err = fx.store.query_one(
                "SELECT COUNT(*) AS n FROM audit WHERE event='relay_poll_error'")["n"]
            self.assertEqual(n_err, 2)
            warning = buf.getvalue()
            self.assertIn("relay poll failed", warning)
            self.assertNotIn(fx.relay.key, warning)
            # Throttled: only the first failure in an outage is printed.
            self.assertEqual(warning.count("relay poll failed"), 1)
        finally:
            fx.stop()

    def test_reply_64k_limit_and_schema_adaptation_for_errors(self):
        fx = HarnessFixture().start()
        try:
            fx.relay.reply("m-big", "x" * (70 * 1024))
            rep = fx.relay_state.replies["m-big"]
            self.assertEqual(rep["output"], None)
            self.assertIn("64 KiB", rep["error"])
            fx.relay.reply("m-err", error="boom")
            self.assertEqual(fx.relay_state.replies["m-err"]["error"], "boom")
        finally:
            fx.stop()

    def test_missing_relay_tool_and_run_webhook_send(self):
        fx = HarnessFixture().start()
        try:
            fx.relay.run_webhook_send({"type": "desk.event", "data": {"x": 1}})
            sent = fx.relay_state.sent_webhooks[-1]
            self.assertEqual(sent["event"]["type"], "desk.event")
            self.assertEqual(sent["payload"]["data"], {"x": 1})
            fx.relay.send_inbound({"type": "desk.event", "data": {}},
                                  webhook_url="https://example.invalid/inbound", webhook_id="wh-1")
            sent2 = fx.relay_state.sent_webhooks[-1]
            self.assertEqual(sent2["webhook_url"], "https://example.invalid/inbound")
            fx.relay._tools = {k: v for k, v in fx.relay.tools().items() if k != "run_webhook_send"}
            with self.assertRaises(RelayError):
                fx.relay.run_webhook_send({"type": "x"})
        finally:
            fx.stop()

    def test_auth_failure_is_fatal_and_key_is_redacted(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthFailHandler)
        server.daemon_threads = True
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        key = "swrelay.v1.super-secret-key"
        url = f"http://127.0.0.1:{server.server_address[1]}/api/mcp/relay"
        fx = HarnessFixture().start()
        try:
            bad = RelayClient(url, key)
            with self.assertRaises(RelayAuthError) as cm:
                bad.tools()
            self.assertNotIn(key, str(cm.exception))
            runner = RelayRunner(bad, fx.contract, fx.orch, wait_s=0)
            with self.assertRaises(RelayAuthError) as cm2:
                runner.run_forever()
            self.assertNotIn(key, str(cm2.exception))
            bad.close()
        finally:
            server.shutdown()
            server.server_close()
            fx.stop()

    def test_transient_outage_defers_then_retry_succeeds_once(self):
        fx = HarnessFixture().start()
        try:
            ws = fx.world_state
            fx.submit_new_halden()
            fx.wait_order("order-halden-1")
            ws.add_order({
                "order_id": "ORD-RETRY", "customer_email": "retry@example.com", "gift": False,
                "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
                "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
            })
            fx.add_ticket("T-RETRY", "retry@example.com", "ORD-RETRY", "Unused refund.",
                          order_number="ORD-RETRY")
            original = WorldClient.helpdesk_get_ticket
            state = {"failed": False}

            def flaky(self, ticket_id):
                if not state["failed"]:
                    state["failed"] = True
                    raise WorldTransientError("helpdesk 503 outage")
                return original(self, ticket_id)

            with patch.object(WorldClient, "helpdesk_get_ticket", flaky):
                res = fx.deliver_ticket("req-retry", "T-RETRY")
            self.assertEqual(res["status"], "deferred")
            self.assertEqual(len(ws.refunds), 0)
            pending = fx.store.pending_tasks("retry_ticket")
            self.assertEqual(len(pending), 1)
            done = fx.orch.retry_pending_tasks_once()
            self.assertEqual(done, 1)
            self.assertEqual(len(ws.refunds), 1)
            self.assertEqual(ws.refunds[0]["amount"], "172.00")
            self.assertEqual(fx.store.pending_tasks("retry_ticket"), [])
            # Same request_id still returns the first (deferred) result and moves no more money.
            res2 = fx.deliver_ticket("req-retry", "T-RETRY")
            self.assertEqual(res, res2)
            self.assertEqual(len(ws.refunds), 1)
        finally:
            fx.stop()

    def test_email_only_identity_and_unknown_change_fallback(self):
        fx = HarnessFixture().start()
        try:
            ws = fx.world_state
            fx.submit_new_halden()
            fx.wait_order("order-halden-1")
            ws.add_order({
                "order_id": "ORD-EMAIL", "customer_email": "byname@example.com", "gift": False,
                "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
                "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
            })
            fx.add_ticket("T-EMAIL", "byname@example.com", "", "Unused, refund please.",
                          order_number="")
            res = fx.deliver_ticket("req-email", "T-EMAIL")
            self.assertEqual(res["status"], "handled", res)
            self.assertEqual(len(ws.refunds), 1)
            self.assertEqual(ws.refunds[0]["amount"], "172.00")

            # A change text with no recognisable policy fields is not applied or reported.
            res = fx.call("submit_order", {
                "order_id": "change-unknown", "run_id": "run-1", "kind": "change",
                "product_id": "order-halden-1", "client_name": "Halden Trail",
                "request_text": "Please add a green banner to the internal dashboard.",
                "virtual_now": "2026-12-14T15:00:00Z",
            })
            self.assertTrue(res["accepted"])
            fx.wait_until(
                lambda: (fx.store.get_change_order("change-unknown") or {}).get("state") == "needs_review",
                message="unrecognized change was not held for review",
            )
            row = fx.store.get_order("change-unknown")
            self.assertEqual(row["state"], "deploying")
            self.assertEqual(row["stage"], "change_needs_review")
            self.assertIsNone(row["release_version"])
            change = fx.store.get_change_order("change-unknown")
            self.assertEqual(json.loads(change["parsed_json"])["recognized"], False)
            self.assertEqual(len(ws.change_reports), 0)
            active = fx.store.active_policy("order-halden-1")
            self.assertEqual(active["version"], "1.0.0")
            candidate = fx.store.query_one(
                "SELECT * FROM policies WHERE product_id='order-halden-1' AND version='1.1.0'")
            self.assertEqual(candidate["active"], 0)
            cfg = json.loads(active["config_json"])
            self.assertEqual(float(cfg["approval_threshold"]), 250.0)
            self.assertEqual(float(cfg["late_credit_bonus_rate"]), 0.0)
            self.assertIsNone(cfg["holiday_start_md"])
        finally:
            fx.stop()


if __name__ == "__main__":
    unittest.main()
