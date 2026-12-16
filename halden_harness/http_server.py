from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .contract import ContractValidationError, FactoryContract
from .orchestrator import Orchestrator
from .util import json_dumps, redact
from .webhook import (
    WebhookVerificationError, parse_webhook_body, verify_standard_webhook,
)


class HarnessHttpServer:
    """Optional HTTPS/HTTP front door with Streamable-HTTP-like MCP JSON-RPC and signed webhook endpoint."""

    def __init__(self, host: str, port: int, contract: FactoryContract, orchestrator: Orchestrator):
        self.host = host
        self.port = port
        self.contract = contract
        self.orchestrator = orchestrator
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _webhook_secrets(self) -> list[str]:
        out: list[str] = []
        for row in self.orchestrator.store.query_all(
            "SELECT world_json FROM orders WHERE kind='new_product' ORDER BY created_at DESC"
        ):
            try:
                w = json.loads(row.get("world_json") or "{}")
                s = w.get("webhook_secret")
                if s and s not in out:
                    out.append(s)
            except Exception:
                pass
        return out

    def make_handler(self):
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "DeliveryHarness/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:
                # Avoid logging headers/body secrets.
                return

            def _send(self, code: int, obj: Any | None = None, ct: str = "application/json") -> None:
                body = b"" if obj is None else json_dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _read_body(self) -> bytes:
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    n = 0
                return self.rfile.read(n) if n > 0 else b""

            def do_GET(self) -> None:
                if self.path.split("?")[0] in ("/health", "/healthz"):
                    self._send(200, {"ok": True, **server_ref.contract.describe()})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                path = self.path.split("?")[0]
                raw = self._read_body()
                if path in ("/mcp", "/mcp/"):
                    self._handle_mcp(raw)
                elif path in ("/webhooks/world", "/webhook"):
                    self._handle_webhook(raw)
                else:
                    self._send(404, {"error": "not found"})

            def _handle_mcp(self, raw: bytes) -> None:
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send(400, {"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32700, "message": "parse error"}})
                    return
                if not isinstance(msg, dict):
                    self._send(400, {"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32600, "message": "invalid request"}})
                    return
                method = msg.get("method")
                req_id = msg.get("id")
                if method and method.startswith("notifications/"):
                    self._send(202, None)
                    return
                if method == "initialize":
                    result = {
                        "protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "delivery-harness", "version": "1.0.0"},
                    }
                    self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                    return
                if method == "tools/list":
                    self._send(200, {"jsonrpc": "2.0", "id": req_id,
                                     "result": {"tools": server_ref.contract.tool_definitions()}})
                    return
                if method == "tools/call":
                    params = msg.get("params") or {}
                    name = params.get("name")
                    args = params.get("arguments") or {}
                    try:
                        out = server_ref.contract.process_tool(str(name), args)
                        result = {
                            "content": [{"type": "text", "text": json_dumps(out)}],
                            "structuredContent": out,
                            "isError": False,
                        }
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                    except ContractValidationError as e:
                        result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                    except Exception as e:
                        result = {"content": [{"type": "text", "text": f"internal error: {e}"}], "isError": True}
                        self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": result})
                    return
                if method == "ping":
                    self._send(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
                    return
                self._send(200, {"jsonrpc": "2.0", "id": req_id,
                                 "error": {"code": -32601, "message": f"method not found: {method}"}})

            def _handle_webhook(self, raw: bytes) -> None:
                headers = {k: v for k, v in self.headers.items()}
                secrets = server_ref._webhook_secrets()
                if not secrets:
                    self._send(503, {"error": "no webhook secret configured"})
                    return
                ok = False
                last_err = ""
                webhook_id = ""
                for secret in secrets:
                    try:
                        webhook_id = verify_standard_webhook(secret, headers, raw)
                        ok = True
                        break
                    except WebhookVerificationError as e:
                        last_err = str(e)
                if not ok:
                    self._send(401, {"error": last_err or "invalid signature"})
                    return
                try:
                    event = parse_webhook_body(raw)
                except WebhookVerificationError as e:
                    self._send(400, {"error": str(e)})
                    return
                try:
                    res = server_ref.orchestrator.accept_webhook(webhook_id, event)
                    self._send(200, {"ok": True, **res})
                except Exception as e:
                    # Persist failed? Return 500 so Sim Hours retries per schedule.
                    self._send(500, {"error": str(e)[:200]})

        return Handler

    def start_background(self) -> None:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self.make_handler())
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="harness-http", daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        self.orchestrator.start_workers()
        self._httpd = ThreadingHTTPServer((self.host, self.port), self.make_handler())
        self._httpd.daemon_threads = True
        self._httpd.serve_forever()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    @property
    def port_actual(self) -> int:
        if self._httpd and self._httpd.server_address:
            return int(self._httpd.server_address[1])
        return self.port
