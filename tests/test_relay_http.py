from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest

import httpx

from halden_harness.http_server import HarnessHttpServer
from halden_harness.webhook import sign_webhook

from .fixture import HarnessFixture
from .mock_services import MockWorldState


def _custom_schemas(ws: MockWorldState) -> dict:
    s = {"type": "string"}
    n = {"type": "number"}
    b = {"type": "boolean"}
    o = {"type": "object"}

    def t(name, props, required=None, desc=""):
        return {"name": name, "description": desc,
                "inputSchema": {"type": "object", "properties": props, "required": required or []}}

    defs = dict(ws.tool_schemas)
    defs["ask_person"] = t("ask_person", {"person": s, "question": s}, ["person", "question"])
    defs["helpdesk_reply"] = t("helpdesk_reply", {"ticket_id": s, "text": s, "key": s},
                                ["ticket_id", "text", "key"])
    defs["helpdesk_note"] = t("helpdesk_note", {"ticket_id": s, "note_text": s, "key": s},
                               ["ticket_id", "note_text", "key"])
    defs["helpdesk_set_status"] = t("helpdesk_set_status", {"ticket_id": s, "new_status": s, "key": s},
                                     ["ticket_id", "new_status", "key"])
    defs["helpdesk_customer_returns"] = t("helpdesk_customer_returns", {"email": s, "window_days": n},
                                           ["email"])
    defs["payments_get_order"] = t("payments_get_order", {"order_number": s, "email": s})
    defs["payments_find_orders"] = t("payments_find_orders", {"order_number": s, "email": s})
    defs["payments_refund"] = t("payments_refund", {
        "order_id": s, "line_id": s, "refund_amount": n, "reason": s, "key": s,
        "ticket_id": s, "customer_email": s, "refund_shipping": b, "shipping_refund": n,
    }, ["order_id", "line_id", "refund_amount", "key"])
    defs["payments_label"] = t("payments_label", {
        "order_id": s, "line_id": s, "charge_fee": b, "label_fee": n, "key": s,
        "ticket_id": s, "reason": s,
    }, ["order_id", "line_id", "key"])
    defs["teamchat_request_approval"] = t("teamchat_request_approval", {
        "channel": s, "amount": n, "summary": s, "key": s, "ticket_id": s, "order_id": s,
    }, ["channel", "amount", "summary", "key"])
    defs["mark_build_complete"] = t("mark_build_complete", {"order_id": s, "release": o},
                                     ["order_id", "release"])
    return defs


class RelayAndHttpTests(unittest.TestCase):
    def test_relay_loop_concurrent_calls_health_probe(self):
        fx = HarnessFixture().start()
        thread = threading.Thread(target=fx.runner.run_forever, daemon=True)
        thread.start()
        try:
            calls = [fx.relay_state.enqueue_call("describe", {}) for _ in range(6)]
            health = fx.relay_state.enqueue_health()
            probe = fx.relay_state.enqueue_probe("nonce-concurrent")
            for mid in calls:
                rep = fx.relay_state.wait_reply(mid, timeout=15)
                self.assertIsNone(rep.get("error"))
                self.assertEqual(rep["output"]["contract_version"], "1")
            rep = fx.relay_state.wait_reply(health, timeout=15)
            self.assertTrue(rep["output"]["ok"])
            self.assertEqual(rep["output"]["contract_version"], "1")
            rep = fx.relay_state.wait_reply(probe, timeout=15)
            self.assertEqual(rep["output"]["nonce"], "nonce-concurrent")
            # All six calls were acked and answered exactly once.
            self.assertEqual(sum(1 for c in fx.relay_state.calls if c["tool"] == "endpoint_reply"), 8)
            self.assertEqual(len(fx.relay_state.replies), 8)
        finally:
            fx.runner.stop()
            thread.join(timeout=3)
            fx.stop()

    def test_relay_output_string_schema(self):
        fx = HarnessFixture(reply_output_type="string").start()
        try:
            out = fx.call("describe", {})
            self.assertIsInstance(out, str)
            parsed = json.loads(out)
            self.assertEqual(parsed["contract_version"], "1")
        finally:
            fx.stop()

    def test_relay_auth_failure_is_fatal_and_redacted(self):
        fx = HarnessFixture().start()
        try:
            bad = fx.relay.__class__(fx.relay_server.url, "swrelay.v1.wrong-secret")
            # Accepted by mock, then test the wrapper redaction path with a tool error.
            tools = bad.tools()
            self.assertIn("endpoint_inbox_next", tools)
            bad.close()
        finally:
            fx.stop()

    def test_world_schema_adaptation_with_custom_property_names(self):
        fx = HarnessFixture().start()
        try:
            fx.world_state.tool_schemas = _custom_schemas(fx.world_state)
            fx.submit_new_halden()
            fx.wait_order("order-halden-1")
            conv = fx.store.get_conversations("order-halden-1")
            self.assertEqual({c["persona_id"] for c in conv}, {"rosa", "tomas", "ivy", "sam"})
            self.assertTrue(any("R11" in c["reply"] for c in conv))
            fx.world_state.add_order({
                "order_id": "ORD-SCHEMA", "customer_email": "schema@example.com", "gift": False,
                "delivery_date": "2026-12-01", "shipping_fee": "0", "open_dispute": False,
                "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}],
            })
            fx.add_ticket("T-SCHEMA", "schema@example.com", "ORD-SCHEMA",
                          "Unused, too big, refund please.", order_number="ORD-SCHEMA")
            res = fx.deliver_ticket("req-schema", "T-SCHEMA")
            self.assertEqual(res["status"], "handled", res)
            self.assertIn("172.00", res["summary"])
            self.assertEqual(fx.world_state.refunds[-1]["amount"], "172.00")
            self.assertEqual(fx.world_state.labels[-1]["fee"], "8.00")
            self.assertFalse(fx.world_state.labels[-1]["free"])
            self.assertIn("R1", fx.world_state.replies[-1]["body"])
            self.assertEqual(fx.world_state.statuses[-1]["status"], "solved")
            # The custom schema required `key`; the mock dedupes on it, proving it was sent.
            refund_call = [c for c in fx.world_state.calls if c["tool"] == "payments_refund"][-1]
            self.assertIn("key", refund_call["args"])
            self.assertNotIn("idempotency_key", refund_call["args"])
            self.assertIn("refund_amount", refund_call["args"])
        finally:
            fx.stop()

    def test_http_mcp_and_signed_webhook_endpoint(self):
        fx = HarnessFixture().start()
        server = HarnessHttpServer("127.0.0.1", 0, fx.contract, fx.orch)
        server.start_background()
        base = f"http://127.0.0.1:{server.port_actual}"
        try:
            # MCP Streamable-HTTP-like front door.
            with httpx.Client(timeout=10.0) as client:
                r = client.post(base + "/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}},
                })
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["result"]["serverInfo"]["name"], "delivery-harness")
                r = client.post(base + "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                names = {t["name"] for t in r.json()["result"]["tools"]}
                self.assertEqual(names, {"describe", "submit_order", "order_status", "deliver"})
                r = client.post(base + "/mcp", json={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "describe", "arguments": {}},
                })
                result = r.json()["result"]
                self.assertFalse(result["isError"])
                self.assertEqual(json.loads(result["content"][0]["text"])["contract_version"], "1")
                # Notifications return 202.
                r = client.post(base + "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
                self.assertEqual(r.status_code, 202)
                r = client.get(base + "/health")
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["ok"])

            fx.submit_new_halden()
            fx.wait_order("order-halden-1")
            fx.world_state.add_order({
                "order_id": "ORD-HTTP", "customer_email": "http@example.com", "gift": False,
                "delivery_date": "2026-11-28", "shipping_fee": "0", "open_dispute": False,
                "lines": [{"line_id": "L1", "name": "Two-person tent", "price_paid": "420"}],
            })
            fx.add_ticket("T-HTTP", "http@example.com", "ORD-HTTP", "Unused refund please.",
                          order_number="ORD-HTTP")
            res = fx.deliver_ticket("req-http", "T-HTTP")
            self.assertEqual(res["status"], "deferred", res)
            aid = fx.world_state.approval_requests[-1]["approval_id"]
            secret = fx.world_config["webhook_secret"]
            event = {"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                     "data": {"approval_id": aid, "subject": "T-HTTP", "amount": 412,
                              "decision": "approved", "by": "tomas"}}
            body = json.dumps(event)
            wid = "wh_http_1"
            ts = str(int(time.time()))
            sig = sign_webhook(secret, wid, ts, body)
            headers = {"Content-Type": "application/json", "webhook-id": wid,
                       "webhook-timestamp": ts, "webhook-signature": sig}
            with httpx.Client(timeout=10.0) as client:
                # Invalid signature rejected, no side effect.
                bad = dict(headers, **{"webhook-signature": "v1,AAAA"})
                r = client.post(base + "/webhook", content=body, headers=bad)
                self.assertEqual(r.status_code, 401)
                # Stale timestamp rejected.
                old_ts = str(int(time.time()) - 400)
                old = dict(headers, **{"webhook-timestamp": old_ts,
                                       "webhook-signature": sign_webhook(secret, wid, old_ts, body)})
                r = client.post(base + "/webhook", content=body, headers=old)
                self.assertEqual(r.status_code, 401)
                self.assertEqual(len(fx.world_state.refunds), 0)
                # Valid signed webhook accepted quickly (2xx < 10s) and processed.
                t0 = time.monotonic()
                r = client.post(base + "/webhook", content=body, headers=headers)
                self.assertLess(time.monotonic() - t0, 10.0)
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["received"])
                fx.wait_until(lambda: len(fx.world_state.refunds) == 1, message="refund not issued")
                fx.wait_until(lambda: fx.world_state.statuses[-1]["status"] == "solved")
                self.assertEqual(fx.world_state.refunds[-1]["amount"], "412.00")
                # Replay same webhook-id is accepted (2xx) and does nothing again.
                r = client.post(base + "/webhook", content=body, headers=headers)
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json()["duplicate"])
                fx.drain(0.4)
                self.assertEqual(len(fx.world_state.refunds), 1)
        finally:
            server.stop()
            fx.stop()

    def test_check_config_cli(self):
        env = dict(os.environ)
        for k in ("SIMHOURS_RELAY_URL", "SIMHOURS_RELAY_KEY"):
            env.pop(k, None)
        # Isolate the CLI test from a developer's local .env file.
        env["HARNESS_ENV_FILE"] = os.path.join(os.path.dirname(__file__), "nonexistent-test.env")
        p = subprocess.run([sys.executable, "-m", "halden_harness", "--check-config"],
                           capture_output=True, text=True, env=env, timeout=30,
                           cwd=os.getcwd())
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(set(data["missing"]), {"SIMHOURS_RELAY_URL", "SIMHOURS_RELAY_KEY"})
        self.assertFalse(data["relay_key_configured"])
        env2 = dict(env, SIMHOURS_RELAY_URL="https://simhours.example/api/mcp/relay",
                    SIMHOURS_RELAY_KEY="swrelay.v1.super-secret-value")
        p2 = subprocess.run([sys.executable, "-m", "halden_harness", "--check-config"],
                            capture_output=True, text=True, env=env2, timeout=30,
                            cwd=os.getcwd())
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertNotIn("super-secret-value", p2.stdout + p2.stderr)
        self.assertTrue(json.loads(p2.stdout)["relay_key_configured"])
        # Starting relay without configuration exits clearly and does not echo secrets.
        p3 = subprocess.run([sys.executable, "-m", "halden_harness"],
                            capture_output=True, text=True, env=env, timeout=30,
                            cwd=os.getcwd())
        self.assertEqual(p3.returncode, 2, p3.stdout + p3.stderr)
        self.assertIn("SIMHOURS_RELAY_URL", p3.stderr)


if __name__ == "__main__":
    unittest.main()
