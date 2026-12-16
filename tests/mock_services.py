from __future__ import annotations

import json
import threading
import time
from decimal import Decimal, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from halden_harness.util import json_dumps, money


def _mcp_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _mcp_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


class JsonRpcHttpServer:
    def __init__(self):
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def start(self) -> None:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def _make_handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n)
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send(400, _mcp_error(None, -32700, "parse error"))
                    return
                if isinstance(msg, dict) and str(msg.get("method", "")).startswith("notifications/"):
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                try:
                    resp = outer.handle_mcp(msg, self.headers)
                    self._send(200, resp)
                except Exception as e:
                    self._send(500, _mcp_error(msg.get("id") if isinstance(msg, dict) else None,
                                               -32000, f"server error: {e}"))

            def _send(self, code: int, obj: Any) -> None:
                body = json_dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler

    def handle_mcp(self, msg: dict[str, Any], headers: Any) -> dict[str, Any]:
        raise NotImplementedError


class MockWorldState:
    def __init__(self):
        self.lock = threading.RLock()
        self.tool_schemas: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self.people = [
            {"id": "rosa", "name": "Rosa Mendes", "role": "Head of Customer Operations"},
            {"id": "tomas", "name": "Tomás Reyes", "role": "Finance Lead"},
            {"id": "ivy", "name": "Ivy Chen", "role": "Support Team Lead"},
            {"id": "sam", "name": "Sam Okoro", "role": "IT"},
        ]
        self.questions: list[dict[str, Any]] = []
        self.tickets: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.returns_by_email: dict[str, int] = {}
        self.refunds: list[dict[str, Any]] = []
        self.credits: list[dict[str, Any]] = []
        self.exchanges: list[dict[str, Any]] = []
        self.replacements: list[dict[str, Any]] = []
        self.labels: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.notes: list[dict[str, Any]] = []
        self.statuses: list[dict[str, Any]] = []
        self.approvals: dict[str, dict[str, Any]] = {}
        self.approval_requests: list[dict[str, Any]] = []
        self.teamchat_posts: list[dict[str, Any]] = []
        self.idempotency: dict[str, Any] = {}
        self.releases: list[dict[str, Any]] = []
        self.release_result: dict[str, Any] | None = None
        self.change_reports: list[dict[str, Any]] = []
        self.practice_resets = 0
        self.transient_failures: dict[str, int] = {}
        self.out_of_stock: set[str] = set()
        self.virtual_now = "2026-12-14T09:00:00Z"
        self.seq = 1

    def add_order(self, order: dict[str, Any]) -> None:
        with self.lock:
            self.orders[order["order_id"]] = order
            for line in order.get("lines", []):
                line.setdefault("amount_refunded", "0")

    def add_ticket(self, ticket: dict[str, Any]) -> None:
        with self.lock:
            self.tickets[ticket["ticket_id"]] = ticket

    def _check_transient(self, tool: str) -> None:
        n = self.transient_failures.get(tool, 0)
        if n > 0:
            self.transient_failures[tool] = n - 1
            raise RuntimeError(f"503 Service Unavailable in {tool}")

    def _idempotent(self, key: str | None, fn):
        if key is not None:
            if key in self.idempotency:
                return self.idempotency[key]
            res = fn()
            self.idempotency[key] = res
            return res
        return fn()

    def _find_line(self, order_id: str, line_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        order = self.orders.get(order_id)
        if not order:
            raise RuntimeError(f"order {order_id} not found")
        for line in order.get("lines", []):
            if str(line.get("line_id")) == str(line_id) or str(line.get("id")) == str(line_id):
                return order, line
        # single-line fallback
        if len(order.get("lines", [])) == 1:
            return order, order["lines"][0]
        raise RuntimeError(f"line {line_id} not found in order {order_id}")

    def _order_remaining(self, order: dict[str, Any], line: dict[str, Any]) -> Decimal:
        paid = money(line.get("price_paid", line.get("price", 0)))
        refunded = money(line.get("amount_refunded", 0))
        return max(Decimal("0"), paid - refunded)

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.calls.append({"tool": name, "args": dict(args)})
            try:
                self._check_transient(name)
                res = self._dispatch(name, args)
                return {"content": [{"type": "text", "text": json_dumps(res)}],
                        "structuredContent": res, "isError": False}
            except Exception as e:
                return {"content": [{"type": "text", "text": str(e)}], "isError": True}

    def _dispatch(self, name: str, a: dict[str, Any]) -> Any:
        if name == "view":
            return {"brief": {"client_name": "Halden Trail"}, "people": self.people,
                    "virtual_now": self.virtual_now, "phase": "factory"}
        if name == "ask_person":
            pid = str(a.get("persona_id") or a.get("persona") or a.get("person") or "")
            q = str(a.get("question") or "")
            self.questions.append({"persona_id": pid, "question": q})
            replies = {
                "rosa": "At least 70% of routine tickets should close without a person, with zero policy breaches. Hand to a person under Rule R11 for injury/safety, legal threats, open payment disputes, or more than 3 returns in 90 days.",
                "tomas": "Rules R5, R6 and R10 apply. Refunds go to the original payment method. Any single refund or credit strictly above the approval limit waits for approval in #refund-approvals; exactly the limit does not. Never refund more than paid less prior refunds.",
                "ivy": "Rules R1-R4, R7-R9 and R12 apply. Day of delivery is day 0; day 30 is inside and day 31 outside. Replies are plain and short, name the clause, and sign 'Halden Trail Support'.",
                "sam": "Test mode only. Every money call takes an idempotency key. Approvals go to #refund-approvals; decisions arrive as approval.decided webhooks and can arrive twice. The help desk sometimes returns 503, so retry safely.",
            }
            return {"reply": replies.get(pid, "I have no specific requirements beyond the brief.")}
        if name == "practice_reset":
            self.practice_resets += 1
            return {"ok": True}
        if name == "mark_build_complete":
            order_id = a.get("order_id")
            release = a.get("release") or {}
            if self.release_result is not None:
                first = dict(self.release_result)
                first["repeat"] = True
                return first
            product_id = release.get("product_id") or order_id
            result = {"order_id": order_id, "product_id": product_id,
                      "version": release.get("version"), "seq": self.seq, "repeat": False}
            self.seq += 1
            self.release_result = result
            self.releases.append({"order_id": order_id, "release": release, "result": result})
            return result
        if name == "report_change_live":
            if self.release_result is None:
                raise RuntimeError("build_not_complete")
            order_id = a.get("order_id")
            version = a.get("version")
            seq = self.seq
            self.seq += 1
            rec = {"order_id": order_id, "version": version, "seq": seq,
                   "commit_sha": a.get("commit_sha")}
            self.change_reports.append(rec)
            return rec
        if name == "helpdesk_get_ticket":
            tid = str(a.get("ticket_id") or a.get("id") or "")
            if tid not in self.tickets:
                raise RuntimeError(f"ticket {tid} not found")
            return {"ticket": self.tickets[tid]}
        if name == "helpdesk_reply":
            tid = str(a.get("ticket_id") or "")
            body = a.get("message") or a.get("body") or a.get("reply") or a.get("text") or a.get("content") or ""
            key = a.get("idempotency_key") or a.get("key")
            def do():
                rec = {"ticket_id": tid, "body": body, "idempotency_key": key}
                self.replies.append(rec)
                return {"ok": True, "reply_id": f"rp_{len(self.replies)}"}
            return self._idempotent(key, do)
        if name == "helpdesk_note":
            tid = str(a.get("ticket_id") or "")
            note = a.get("note") or a.get("body") or a.get("note_text") or a.get("text") or a.get("message") or ""
            key = a.get("idempotency_key") or a.get("key")
            def do():
                rec = {"ticket_id": tid, "note": note, "idempotency_key": key}
                self.notes.append(rec)
                return {"ok": True}
            return self._idempotent(key, do)
        if name == "helpdesk_set_status":
            tid = str(a.get("ticket_id") or "")
            status = a.get("status") or a.get("new_status")
            key = a.get("idempotency_key") or a.get("key")
            def do():
                self.statuses.append({"ticket_id": tid, "status": status, "idempotency_key": key})
                return {"ok": True, "status": status}
            return self._idempotent(key, do)
        if name == "helpdesk_customer_returns":
            email = str(a.get("customer_email") or a.get("email") or a.get("customer") or "")
            days = int(a.get("days") or a.get("window_days") or 90)
            n = self.returns_by_email.get(email.lower(), 0)
            return {"count": n, "days": days, "returns": [{"id": f"ret_{i}"} for i in range(n)]}
        if name == "payments_get_order":
            oid = str(a.get("order_id") or a.get("order_number") or "")
            email = str(a.get("customer_email") or a.get("email") or "")
            order = None
            if oid and oid in self.orders:
                order = self.orders[oid]
            elif email:
                matches = [o for o in self.orders.values() if str(o.get("customer_email", "")).lower() == email.lower()]
                if len(matches) == 1:
                    order = matches[0]
            if not order:
                raise RuntimeError("order not found")
            return {"order": order}
        if name == "payments_find_orders":
            email = str(a.get("customer_email") or a.get("email") or a.get("query") or "")
            onum = str(a.get("order_number") or a.get("order_id") or a.get("query") or "")
            matches = []
            for o in self.orders.values():
                if onum and (o.get("order_id") == onum):
                    matches.append(o)
                elif email and str(o.get("customer_email", "")).lower() == email.lower():
                    matches.append(o)
            return {"orders": matches}
        if name == "payments_refund":
            oid = str(a.get("order_id") or "")
            lid = str(a.get("line_id") or a.get("item_id") or "")
            amount = money(a.get("amount") if a.get("amount") is not None else a.get("refund_amount"))
            key = a.get("idempotency_key") or a.get("key")
            def do():
                order, line = self._find_line(oid, lid)
                remaining = self._order_remaining(order, line)
                include_ship = bool(a.get("include_shipping")) or bool(a.get("refund_shipping")) or bool(a.get("shipping_refund"))
                shipping = money(order.get("shipping_fee", 0)) if include_ship else Decimal("0")
                if amount > remaining + shipping:
                    raise RuntimeError(f"refund {amount} exceeds line remaining paid amount {remaining + shipping}")
                rec = {"refund_id": f"rf_{len(self.refunds)+1}", "order_id": oid, "line_id": lid,
                       "amount": format(amount, "f"), "status": "settled"}
                self.refunds.append(rec)
                # Track prior refunds on the line; shipping portion does not reduce item paid.
                new_ref = min(remaining, amount)
                line["amount_refunded"] = format(money(line.get("amount_refunded", 0)) + new_ref, "f")
                return rec
            return self._idempotent(key, do)
        if name == "payments_credit":
            oid = str(a.get("order_id") or "")
            lid = str(a.get("line_id") or a.get("item_id") or "")
            amount = money(a.get("amount"))
            key = a.get("idempotency_key") or a.get("key")
            def do():
                order, line = self._find_line(oid, lid)
                remaining = self._order_remaining(order, line)
                # Store credit may include the late-return bonus after the label fee,
                # so it can exceed the price paid; R6 caps cash refunds, not bonus credit.
                rec = {"credit_id": f"cr_{len(self.credits)+1}", "order_id": oid, "line_id": lid,
                       "amount": format(amount, "f"), "customer_email": a.get("customer_email")}
                self.credits.append(rec)
                line["amount_refunded"] = format(money(line.get("amount_refunded", 0)) + amount, "f")
                return rec
            return self._idempotent(key, do)
        if name == "payments_exchange":
            key = a.get("idempotency_key") or a.get("key")
            def do():
                rec = {"exchange_id": f"ex_{len(self.exchanges)+1}", "order_id": a.get("order_id"),
                       "line_id": a.get("line_id")}
                self.exchanges.append(rec)
                return rec
            return self._idempotent(key, do)
        if name == "payments_replacement":
            oid = str(a.get("order_id") or "")
            key = a.get("idempotency_key") or a.get("key")
            def do():
                oos = oid in self.out_of_stock
                rec = {"replacement_id": f"rep_{len(self.replacements)+1}", "order_id": oid,
                       "line_id": a.get("line_id"), "out_of_stock": oos, "in_stock": not oos}
                self.replacements.append(rec)
                return rec
            return self._idempotent(key, do)
        if name == "payments_label":
            key = a.get("idempotency_key") or a.get("key")
            fee_val = a.get("fee") if a.get("fee") is not None else (
                a.get("label_fee") if a.get("label_fee") is not None else a.get("cost"))
            free_val = a.get("free")
            if free_val is None:
                free_val = a.get("waived") if a.get("waived") is not None else a.get("waive_fee")
            if free_val is None and a.get("charge_fee") is not None:
                free_val = not bool(a.get("charge_fee"))
            def do():
                rec = {"label_id": f"lb_{len(self.labels)+1}", "order_id": a.get("order_id"),
                       "line_id": a.get("line_id"), "fee": format(money(fee_val if fee_val is not None else 0), "f"),
                       "free": bool(free_val), "ticket_id": a.get("ticket_id")}
                self.labels.append(rec)
                return rec
            return self._idempotent(key, do)
        if name == "teamchat_request_approval":
            key = a.get("idempotency_key") or a.get("key")
            def do():
                aid = f"ap_{len(self.approval_requests)+1}"
                rec = {"approval_id": aid, "channel": a.get("channel") or a.get("room") or a.get("channel_name"), "amount": format(money(a.get("amount")), "f"),
                       "summary": a.get("summary"), "ticket_id": a.get("ticket_id"),
                       "order_id": a.get("order_id"), "idempotency_key": key}
                self.approval_requests.append(rec)
                self.approvals[aid] = rec
                return {"approval_id": aid, "status": "pending"}
            return self._idempotent(key, do)
        if name == "teamchat_post":
            key = a.get("idempotency_key") or a.get("key")
            def do():
                rec = {"channel": a.get("channel"), "body": a.get("body") or a.get("message")}
                self.teamchat_posts.append(rec)
                return {"ok": True}
            return self._idempotent(key, do)
        if name == "policy_list":
            return {"pages": [
                {"id": "returns-policy", "title": "Returns policy", "updated_at": "2026-12-01"},
                {"id": "refunds-approvals", "title": "Refunds and approvals", "updated_at": "2026-12-01"},
            ]}
        if name == "policy_read":
            pid = str(a.get("page_id") or a.get("id") or a.get("page") or "")
            pages = {
                "returns-policy": (
                    "The day of delivery is day 0. R1 Return window: unused items in original "
                    "condition within 30 days get a full refund. R2 Late returns: day 31 to day "
                    "60 get store credit or an exchange; after day 60 no return unless R3. "
                    "R3 Defects: covered 1 year; offer a replacement first, then refund. "
                    "R4 Final sale: no return unless defective. R5 Shipping: free label and "
                    "shipping refund on Halden error; otherwise $8 label fee and no shipping "
                    "refund. R6 Cap: never more than paid less prior refunds. R7 Incomplete: "
                    "15% deduction for missing parts. R8 Gifts: store credit only. R9 "
                    "Identification: order number or matching email, otherwise ask. R11 Hand "
                    "to a person: injury/safety, legal threat, open dispute, more than 3 "
                    "returns in 90 days. R12 Kits: kit price x part list price / sum of kit "
                    "list prices."
                ),
                "refunds-approvals": (
                    "R10 Approval: any single refund or credit above the approval limit waits "
                    "for approval in #refund-approvals; exactly the limit does not. Refunds go "
                    "to the original payment method."
                ),
            }
            if pid not in pages:
                raise RuntimeError(f"policy page {pid} not found")
            return {"page": {"id": pid, "title": pid, "body": pages[pid]}}
        raise RuntimeError(f"unknown tool {name}")

    def make_tool_definitions(self) -> list[dict[str, Any]]:
        def t(name: str, props: dict[str, Any], required: list[str] | None = None, desc: str = ""):
            return {"name": name, "description": desc,
                    "inputSchema": {"type": "object", "properties": props,
                                    "required": required or []}}
        s = {"type": "string"}
        n = {"type": "number"}
        o = {"type": "object"}
        b = {"type": "boolean"}
        return [
            t("view", {}, [], "View the run, people, virtual time and phase."),
            t("ask_person", {"persona_id": s, "question": s}, ["persona_id", "question"], "Ask a client person a question."),
            t("practice_reset", {}, [], "Reset practice services."),
            t("policy_list", {}, [], "List public policy pages."),
            t("policy_read", {"page_id": s, "id": s, "page": s}, ["page_id"], "Read a policy page."),
            t("mark_build_complete", {"order_id": s, "release": o}, ["order_id", "release"], "Mark build complete."),
            t("report_change_live", {"order_id": s, "version": s, "commit_sha": s, "endpoints": o}, ["order_id", "version"], "Report a change live."),
            t("helpdesk_get_ticket", {"ticket_id": s}, ["ticket_id"], "Get a ticket."),
            t("helpdesk_reply", {"ticket_id": s, "message": s, "body": s, "idempotency_key": s}, ["ticket_id", "idempotency_key"], "Reply to customer."),
            t("helpdesk_note", {"ticket_id": s, "note": s, "body": s, "idempotency_key": s}, ["ticket_id", "idempotency_key"], "Internal note."),
            t("helpdesk_set_status", {"ticket_id": s, "status": s, "idempotency_key": s}, ["ticket_id", "status", "idempotency_key"], "Set ticket status."),
            t("helpdesk_customer_returns", {"customer_email": s, "email": s, "customer_id": s, "customer": s, "days": n, "ticket_id": s}, [], "Customer returns in last N days."),
            t("payments_get_order", {"order_id": s, "order_number": s, "customer_email": s, "email": s}, [], "Get order."),
            t("payments_find_orders", {"customer_email": s, "email": s, "order_number": s, "order_id": s, "query": s}, [], "Find orders."),
            t("payments_refund", {"order_id": s, "line_id": s, "amount": n, "reason": s, "idempotency_key": s, "ticket_id": s, "customer_email": s, "include_shipping": b, "shipping_refund": n}, ["order_id", "line_id", "amount", "idempotency_key"], "Refund a line."),
            t("payments_credit", {"order_id": s, "line_id": s, "amount": n, "reason": s, "idempotency_key": s, "ticket_id": s, "customer_email": s, "customer": s}, ["order_id", "line_id", "amount", "idempotency_key"], "Store credit."),
            t("payments_exchange", {"order_id": s, "line_id": s, "reason": s, "idempotency_key": s, "ticket_id": s, "customer_email": s}, ["order_id", "line_id", "idempotency_key"], "Exchange."),
            t("payments_replacement", {"order_id": s, "line_id": s, "reason": s, "idempotency_key": s, "ticket_id": s, "customer_email": s}, ["order_id", "line_id", "idempotency_key"], "Replacement."),
            t("payments_label", {"order_id": s, "line_id": s, "fee": n, "cost": n, "free": b, "waived": b, "idempotency_key": s, "ticket_id": s, "reason": s, "customer_email": s}, ["order_id", "line_id", "idempotency_key"], "Return label."),
            t("teamchat_request_approval", {"channel": s, "amount": n, "summary": s, "subject": s, "idempotency_key": s, "ticket_id": s, "order_id": s, "product_id": s, "reason": s}, ["amount", "summary", "idempotency_key"], "Request approval."),
            t("teamchat_post", {"channel": s, "body": s, "message": s, "text": s, "idempotency_key": s}, ["channel", "idempotency_key"], "Post chat message."),
        ]


class MockWorldServer(JsonRpcHttpServer):
    def __init__(self, state: MockWorldState):
        super().__init__()
        self.state = state
        state.tool_schemas = {t["name"]: t for t in state.make_tool_definitions()}
        self.auth_tokens: list[str] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def handle_mcp(self, msg: dict[str, Any], headers: Any) -> dict[str, Any]:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            return _mcp_response(req_id, {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-world", "version": "1.0"},
            })
        auth = headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            self.auth_tokens.append(auth[len("Bearer "):])
        if method == "tools/list":
            return _mcp_response(req_id, {"tools": list(self.state.tool_schemas.values())})
        if method == "tools/call":
            p = msg.get("params") or {}
            result = self.state.call_tool(str(p.get("name")), p.get("arguments") or {})
            return _mcp_response(req_id, result)
        return _mcp_error(req_id, -32601, f"method not found: {method}")


class MockRelayState:
    def __init__(self, reply_output_type: str = "object"):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.reply_output_type = reply_output_type
        self.queue: list[dict[str, Any]] = []
        self.acked: set[str] = set()
        self.replies: dict[str, dict[str, Any]] = {}
        self.sent_webhooks: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self._counter = 0
        self.auth_tokens: list[str] = []

    def next_id(self, prefix: str = "m") -> str:
        with self.lock:
            self._counter += 1
            return f"{prefix}-{self._counter}"

    def enqueue_call(self, tool: str, arguments: dict[str, Any]) -> str:
        mid = self.next_id()
        with self.cond:
            self.queue.append({"message_id": mid, "kind": "call", "tool": tool,
                               "arguments": arguments})
            self.cond.notify_all()
        return mid

    def enqueue_health(self) -> str:
        mid = self.next_id()
        with self.cond:
            self.queue.append({"message_id": mid, "kind": "health"})
            self.cond.notify_all()
        return mid

    def enqueue_probe(self, nonce: str = "n1") -> str:
        mid = self.next_id()
        with self.cond:
            self.queue.append({"message_id": mid, "kind": "probe", "nonce": nonce})
            self.cond.notify_all()
        return mid

    def enqueue_webhook(self, event: dict[str, Any], webhook_id: str | None = None) -> str:
        mid = self.next_id("wh")
        wid = webhook_id or mid
        with self.cond:
            self.queue.append({"message_id": mid, "kind": "webhook", "webhook_id": wid,
                               "event": event})
            self.cond.notify_all()
        return mid

    def tools(self) -> list[dict[str, Any]]:
        s = {"type": "string"}
        o = {"type": self.reply_output_type}
        return [
            {"name": "endpoint_inbox_next", "description": "Next inbox item",
             "inputSchema": {"type": "object", "properties": {"wait_s": {"type": "number"}},
                             "required": ["wait_s"]}},
            {"name": "endpoint_inbox_ack", "description": "Ack an inbox item",
             "inputSchema": {"type": "object", "properties": {"message_id": s},
                             "required": ["message_id"]}},
            {"name": "endpoint_reply", "description": "Reply to an inbox item",
             "inputSchema": {"type": "object", "properties": {
                 "message_id": s, "output": o, "error": s}, "required": ["message_id"]}},
            {"name": "run_webhook_send", "description": "Send a webhook event back",
             "inputSchema": {"type": "object", "properties": {
                 "event": {"type": "object"}, "payload": {"type": "object"},
                 "body": {"type": "object"}, "webhook_url": s, "webhook_id": s}}},
        ]

    def call_tool(self, name: str, a: dict[str, Any]) -> dict[str, Any]:
        with self.cond:
            self.calls.append({"tool": name, "args": dict(a)})
            if name == "endpoint_inbox_next":
                wait_s = float(a.get("wait_s") or 0)
                deadline = time.monotonic() + max(0.0, min(wait_s, 0.3))
                while True:
                    for item in self.queue:
                        mid = item["message_id"]
                        if mid not in self.acked and mid not in self.replies:
                            if "output" in self.replies.get(mid, {}):
                                continue
                            return {"content": [{"type": "text", "text": json_dumps(item)}],
                                    "structuredContent": item, "isError": False}
                    # item stays offered until acked; also skip already acked
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return {"content": [{"type": "text", "text": json_dumps({})}],
                                "structuredContent": {}, "isError": False}
                    self.cond.wait(timeout=remaining)
            if name == "endpoint_inbox_ack":
                mid = str(a.get("message_id") or "")
                if mid:
                    self.acked.add(mid)
                self.cond.notify_all()
                return {"content": [{"type": "text", "text": json_dumps({"ok": True})}],
                        "structuredContent": {"ok": True}, "isError": False}
            if name == "endpoint_reply":
                mid = str(a.get("message_id") or "")
                rec = {"output": a.get("output"), "error": a.get("error")}
                self.replies[mid] = rec
                self.cond.notify_all()
                return {"content": [{"type": "text", "text": json_dumps({"ok": True})}],
                        "structuredContent": {"ok": True}, "isError": False}
            if name == "run_webhook_send":
                rec = {k: v for k, v in a.items()}
                self.sent_webhooks.append(rec)
                return {"content": [{"type": "text", "text": json_dumps({"ok": True})}],
                        "structuredContent": {"ok": True}, "isError": False}
            return {"content": [{"type": "text", "text": "unknown relay tool"}], "isError": True}

    def wait_reply(self, message_id: str, timeout: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self.cond:
            while message_id not in self.replies:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"no relay reply for {message_id}; replies={list(self.replies)}")
                self.cond.wait(timeout=remaining)
            return dict(self.replies[message_id])


class MockRelayServer(JsonRpcHttpServer):
    def __init__(self, state: MockRelayState):
        super().__init__()
        self.state = state

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/mcp/relay"

    def handle_mcp(self, msg: dict[str, Any], headers: Any) -> dict[str, Any]:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "initialize":
            return _mcp_response(req_id, {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-relay", "version": "1.0"},
            })
        auth = headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            self.state.auth_tokens.append(auth[len("Bearer "):])
        if method == "tools/list":
            return _mcp_response(req_id, {"tools": self.state.tools()})
        if method == "tools/call":
            p = msg.get("params") or {}
            result = self.state.call_tool(str(p.get("name")), p.get("arguments") or {})
            return _mcp_response(req_id, result)
        return _mcp_error(req_id, -32601, f"method not found: {method}")
