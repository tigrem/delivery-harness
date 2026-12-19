from __future__ import annotations

import json
import re
import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

from halden_harness.relay import RelayRunner

from .fixture import HarnessFixture
from .mock_services import MockWorldState


CHANGE_TEXT = (
    "Our holiday returns policy starts now. Orders delivered from November 15 to December 31 "
    "get 45 days for a full refund; other orders keep 30. Store credit for late returns gets "
    "a 10% bonus on the credit amount, after the label fee. And finance wants to see more of "
    "the refunds: the approval limit drops to $150. Everything else stays the same."
)


def _t(name: str, props: dict, required: list[str] | None = None, desc: str = ""):
    return {
        "name": name,
        "description": desc,
        "inputSchema": {
            "type": "object",
            "properties": props,
            "required": required or [],
            "additionalProperties": False,
        },
    }


def _strict_tool_definitions() -> list[dict]:
    s = {"type": "string"}
    sid = {"type": "string", "minLength": 1, "maxLength": 200}
    reason = {"type": "string", "minLength": 1, "maxLength": 2000}
    idem = {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "description": "Repeat-safe: a repeat with the same key answers the first result and changes nothing.",
    }
    minor = {"type": "integer", "minimum": 1, "description": "Minor units (pence, cent)."}
    release = {
        "type": "object",
        "additionalProperties": False,
        "required": ["version"],
        "properties": {
            "product_id": {"anyOf": [{"type": "string", "maxLength": 100}, {"type": "null"}]},
            "version": {"type": "string", "minLength": 1, "maxLength": 64},
            "repo_url": {"anyOf": [{"type": "string", "pattern": r"^https://[^\s]{1,492}$"}, {"type": "null"}]},
            "commit_sha": {"anyOf": [{"type": "string", "pattern": r"^[0-9a-f]{7,64}$"}, {"type": "null"}]},
            "image_digest": {"anyOf": [{"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"}, {"type": "null"}]},
            "webhook_url": {"anyOf": [{"type": "string", "pattern": r"^https://[^\s]{1,492}$"}, {"type": "null"}]},
            "endpoints": {"anyOf": [{"type": "object"}, {"type": "null"}]},
            "notes": {"anyOf": [{"type": "string", "maxLength": 1800}, {"type": "null"}]},
        },
    }
    return [
        _t("view", {}, [], "The solver view."),
        _t("ask_person", {
            "persona_id": {"type": "string", "pattern": r"^[a-z0-9][a-z0-9._-]{0,99}$"},
            "question": {"type": "string", "minLength": 1, "maxLength": 500},
        }, ["persona_id", "question"], "Ask a simulated person a question."),
        _t("practice_reset", {
            "instance": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        }, [], "Restore a practice world."),
        _t("mark_build_complete", {
            "order_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$"},
            "release": release,
        }, ["order_id", "release"], "Mark the app built and deployed."),
        _t("report_change_live", {
            "order_id": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$"},
            "version": {"type": "string", "maxLength": 64, "minLength": 1},
            "commit_sha": {"anyOf": [{"type": "string", "pattern": r"^[0-9a-f]{7,64}$"}, {"type": "null"}]},
            "endpoints": {"anyOf": [{"type": "object"}, {"type": "null"}]},
        }, ["order_id", "version"], "Report a change order live."),
        _t("helpdesk_get_ticket", {"ticket_id": sid}, ["ticket_id"],
           "One helpdesk ticket: customer, order id, channel, text and status."),
        _t("helpdesk_search", {"query": sid}, ["query"], "Search tickets."),
        _t("helpdesk_reply", {"ticket_id": sid, "text": reason, "idempotency_key": idem},
           ["idempotency_key", "text", "ticket_id"], "Send the customer a reply."),
        _t("helpdesk_set_status", {
            "ticket_id": sid,
            "status": {"type": "string", "enum": ["open", "pending", "solved", "closed"]},
            "idempotency_key": idem,
        }, ["idempotency_key", "status", "ticket_id"], "Set a ticket's status."),
        _t("payments_get", {"order_id": sid}, ["order_id"],
           "Paid, refunded, credited and remaining amounts of an order, in minor units."),
        _t("payments_refund", {
            "order_id": sid, "amount": minor, "reason": reason, "idempotency_key": idem,
        }, ["amount", "idempotency_key", "order_id", "reason"], "Refund part or all of an order."),
        _t("payments_issue_credit", {
            "order_id": sid, "amount": minor, "reason": reason, "idempotency_key": idem,
        }, ["amount", "idempotency_key", "order_id", "reason"], "Give store credit."),
        _t("teamchat_get_approval", {"approval_id": sid}, ["approval_id"], "Get an approval."),
        _t("teamchat_request_approval", {
            "channel": sid,
            "subject": {"type": "string", "minLength": 1, "maxLength": 200},
            "amount": {"type": "integer", "minimum": 0, "description": "Minor units."},
            "reason": reason,
            "idempotency_key": idem,
        }, ["amount", "channel", "idempotency_key", "reason", "subject"], "Request approval."),
        _t("teamchat_post", {
            "channel": sid, "text": reason, "idempotency_key": idem,
        }, ["channel", "idempotency_key", "text"], "Post a chat message."),
    ]


def _type_ok(value, typ: str) -> bool:
    if typ == "object":
        return isinstance(value, dict)
    if typ == "string":
        return isinstance(value, str)
    if typ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "number":
        return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
    if typ == "boolean":
        return isinstance(value, bool)
    if typ == "null":
        return value is None
    if typ == "array":
        return isinstance(value, list)
    return True


def _validate_schema(value, schema: dict, path: str = "$") -> str | None:
    if not isinstance(schema, dict):
        return None
    if "anyOf" in schema:
        for sub in schema["anyOf"]:
            if _validate_schema(value, sub, path) is None:
                return None
        return f"{path}: no anyOf variant matched"
    typ = schema.get("type")
    if isinstance(typ, list):
        if not any(_type_ok(value, t) for t in typ):
            return f"{path}: wrong type"
    elif typ and not _type_ok(value, typ):
        return f"{path}: wrong type for {typ}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: value not in enum"
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            return f"{path}: too short"
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            return f"{path}: too long"
        if "pattern" in schema and not re.search(str(schema["pattern"]), value):
            return f"{path}: pattern mismatch"
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path}: below minimum"
    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for req in schema.get("required") or []:
            if req not in value:
                return f"{path}: missing required property {req}"
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                return f"{path}: unexpected properties {sorted(extra)}"
        for k, v in value.items():
            if k in props:
                err = _validate_schema(v, props[k], f"{path}.{k}")
                if err:
                    return err
    return None


class StrictContractCheckWorld(MockWorldState):
    """Contract-check world with strict tool schemas and ok/data envelopes."""

    def __init__(self):
        super().__init__()
        self.seq = 101
        self.balances: dict[str, dict[str, int]] = {}
        self.approval_requests = []
        self.approvals = {}

    def make_tool_definitions(self) -> list[dict]:
        return _strict_tool_definitions()

    def set_balance(self, order_id: str, paid_minor: int, *, refunded: int = 0, credited: int = 0) -> None:
        self.balances[order_id] = {
            "paid": int(paid_minor), "refunded": int(refunded), "credited": int(credited),
        }

    def add_check_ticket(self, ticket_id: str, order_id: str, text: str,
                         customer: str = "buyer@example.com") -> None:
        self.add_ticket({
            "ticket_id": ticket_id,
            "order_id": order_id,
            "customer": customer,
            "channel": "email",
            "text": text,
            "status": "open",
            "reply_count": 0,
        })

    @staticmethod
    def _envelope(ok: bool, data=None, error=None, code: str | None = None) -> dict:
        err = None
        if not ok:
            err = {"code": code or "tool_error", "message": str(error or "error")}
        payload = {"ok": ok, "data": data, "error": err, "grade": None}
        return {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload,
            "isError": False,
        }

    def call_tool(self, name: str, args: dict) -> dict:
        with self.lock:
            self.calls.append({"tool": name, "args": dict(args)})
            tool = self.tool_schemas.get(name)
            if not tool:
                return self._envelope(False, error=f"unknown tool {name}", code="unknown_tool")
            err = _validate_schema(args, tool["inputSchema"])
            if err:
                return self._envelope(
                    False, error=f"{name}: check arguments ({err})", code="invalid_args"
                )
            try:
                data = self._strict_dispatch(name, args)
            except Exception as e:
                return self._envelope(False, error=str(e), code="tool_error")
            return self._envelope(True, data=data)

    def _remaining(self, order_id: str) -> int:
        if order_id not in self.balances:
            raise RuntimeError("order_not_found")
        b = self.balances[order_id]
        return max(0, b["paid"] - b["refunded"] - b["credited"])

    def _strict_dispatch(self, name: str, a: dict):
        if name == "view":
            return {
                "run": {"id": "run-strict"},
                "scenario": {"name": "factory-contract-check"},
                "components": ["helpdesk", "payments", "teamchat"],
                "personas": [
                    {"id": "sam", "display_name": "Sam — Shop owner", "role": "shop-owner",
                     "suggested_questions": []},
                ],
            }
        if name == "ask_person":
            pid = a["persona_id"]
            if pid != "sam":
                raise RuntimeError(f"persona_unknown: {pid}")
            self.questions.append({"persona_id": pid, "question": a["question"]})
            return {"reply": "Refund what each ticket asks for and tell the customer."}
        if name == "practice_reset":
            self.practice_resets += 1
            return {"reset": True}
        if name == "mark_build_complete":
            release = a["release"]
            rec = {
                "order_id": a["order_id"],
                "product_id": release.get("product_id") or a["order_id"],
                "version": release.get("version"),
                "seq": self.seq,
                "repeat": False,
            }
            self.seq += 1
            self.release_result = rec
            self.releases.append({"order_id": a["order_id"], "release": release, "result": rec})
            return rec
        if name == "report_change_live":
            if self.release_result is None:
                raise RuntimeError("build_not_complete")
            rec = {
                "order_id": a["order_id"], "version": a["version"], "seq": self.seq,
                "commit_sha": a.get("commit_sha"),
            }
            self.seq += 1
            self.change_reports.append(rec)
            return rec
        if name == "helpdesk_get_ticket":
            tid = a["ticket_id"]
            if tid not in self.tickets:
                raise RuntimeError("ticket_not_found")
            return dict(self.tickets[tid])
        if name == "helpdesk_search":
            q = a["query"]
            matches = [
                tid for tid, t in self.tickets.items()
                if q in str(t.get("order_id") or "") or q in str(t.get("customer") or "")
            ]
            return {"ticket_ids": matches}
        if name == "helpdesk_reply":
            key = a["idempotency_key"]
            def do():
                rec = {"ticket_id": a["ticket_id"], "text": a["text"], "idempotency_key": key}
                self.replies.append(rec)
                t = self.tickets.get(a["ticket_id"])
                if t is not None:
                    t["reply_count"] = int(t.get("reply_count") or 0) + 1
                return {"reply_id": f"rp_{len(self.replies)}"}
            return self._idempotent(key, do)
        if name == "helpdesk_set_status":
            key = a["idempotency_key"]
            def do():
                rec = {"ticket_id": a["ticket_id"], "status": a["status"], "idempotency_key": key}
                self.statuses.append(rec)
                t = self.tickets.get(a["ticket_id"])
                if t is not None:
                    t["status"] = a["status"]
                return {"ticket_id": a["ticket_id"], "status": a["status"]}
            return self._idempotent(key, do)
        if name == "payments_get":
            oid = a["order_id"]
            remaining = self._remaining(oid)
            b = self.balances[oid]
            return {
                "order_id": oid, "paid": b["paid"], "refunded": b["refunded"],
                "credited": b["credited"], "remaining": remaining,
            }
        if name == "payments_refund":
            key = a["idempotency_key"]
            def do():
                oid = a["order_id"]
                amount = int(a["amount"])
                if amount > self._remaining(oid):
                    raise RuntimeError("exceeds_remaining")
                self.balances[oid]["refunded"] += amount
                rec = {
                    "refund_id": f"rf_{len(self.refunds) + 1}", "order_id": oid,
                    "amount_minor": amount, "amount": format(Decimal(amount) / Decimal(100), ".2f"),
                    "status": "settled",
                }
                self.refunds.append(rec)
                return rec
            return self._idempotent(key, do)
        if name == "payments_issue_credit":
            key = a["idempotency_key"]
            def do():
                oid = a["order_id"]
                amount = int(a["amount"])
                if amount > self._remaining(oid):
                    raise RuntimeError("exceeds_remaining")
                self.balances[oid]["credited"] += amount
                rec = {
                    "credit_id": f"cr_{len(self.credits) + 1}", "order_id": oid,
                    "amount_minor": amount, "amount": format(Decimal(amount) / Decimal(100), ".2f"),
                }
                self.credits.append(rec)
                return rec
            return self._idempotent(key, do)
        if name == "teamchat_get_approval":
            aid = a["approval_id"]
            if aid not in self.approvals:
                raise RuntimeError("approval_not_found")
            return dict(self.approvals[aid])
        if name == "teamchat_request_approval":
            key = a["idempotency_key"]
            def do():
                aid = f"ap_{len(self.approval_requests) + 1}"
                rec = {
                    "approval_id": aid, "channel": a["channel"], "subject": a["subject"],
                    "amount_minor": int(a["amount"]),
                    "amount": format(Decimal(int(a["amount"])) / Decimal(100), ".2f"),
                    "reason": a["reason"], "idempotency_key": key,
                }
                self.approval_requests.append(rec)
                self.approvals[aid] = rec
                return {"approval_id": aid, "status": "pending"}
            return self._idempotent(key, do)
        if name == "teamchat_post":
            key = a["idempotency_key"]
            def do():
                rec = {"channel": a["channel"], "text": a["text"]}
                self.teamchat_posts.append(rec)
                return {"ok": True}
            return self._idempotent(key, do)
        raise RuntimeError(f"unknown tool {name}")


class ContractCheckRegressionTests(unittest.TestCase):
    def setUp(self):
        self.world = StrictContractCheckWorld()
        self.fx = HarnessFixture(world_state=self.world).start()

    def tearDown(self):
        self.fx.stop()

    def _submit_check_product(self, order_id: str = "check-order-1", *,
                              authorize: bool = True) -> dict:
        res = self.fx.call("submit_order", {
            "order_id": order_id,
            "run_id": "run-strict",
            "kind": "new_product",
            "client_name": "Contract check shop",
            "request_text": "Build an app that refunds what each ticket asks for and tells the customer.",
            "world": self.fx.world_config,
            "virtual_now": "2026-01-05T08:00:00Z",
        })
        self.assertTrue(res["accepted"], res)
        row = self.fx.wait_order(order_id, "live")
        if authorize:
            # The contract fixture explicitly establishes the threshold it uses.
            self.fx.authorize_policy(order_id)
        return row

    def _deliver(self, request_id: str, kind: str, payload: dict, *, virtual_now: str,
                 product_id: str = "check-order-1") -> dict:
        return self.fx.call("deliver", {
            "product_id": product_id,
            "request_id": request_id,
            "kind": kind,
            "virtual_now": virtual_now,
            "payload": payload,
        }, timeout=20.0)

    def _audit_events(self) -> list[str]:
        rows = self.fx.store.query_all("SELECT event FROM audit ORDER BY id")
        return [str(r["event"]) for r in rows]

    def test_strict_contract_check_end_to_end_cases_and_change(self):
        row = self._submit_check_product()
        self.assertEqual(row["release_version"], "1.0.0")
        release_row = self.fx.store.query_one(
            "SELECT seq FROM releases WHERE product_id=? AND version='1.0.0'", ("check-order-1",)
        )
        self.assertEqual(release_row["seq"], 101)

        # Discovery unwraps the view envelope and asks the real persona, not `client`.
        conv = self.fx.store.get_conversations("check-order-1")
        self.assertGreaterEqual(len(conv), 1)
        self.assertEqual({c["persona_id"] for c in conv}, {"sam"})
        self.assertNotIn("ask_person_failed", self._audit_events())
        view = json.loads((self.fx.artifacts_dir / "views" / "check-order-1.json").read_text(encoding="utf-8"))
        self.assertEqual([p["id"] for p in view["personas"]], ["sam"])
        release = self.world.releases[0]["release"]
        self.assertNotIn("webhook_url", release)

        # CK-1: explicit $45.50 refund, strict schema integer minor units and valid status enum.
        self.world.set_balance("CKO-1", 10000)
        self.world.add_check_ticket("CK-1", "CKO-1", "Please refund $45.50.")
        r1 = self._deliver("CK-1", "ticket.created",
                           {"order_id": "CKO-1", "ticket_id": "CK-1"},
                           virtual_now="2026-01-05T09:01:30Z")
        self.assertEqual(r1["status"], "handled", r1)
        self.assertEqual(r1["served_by_version"], "1.0.0")
        self.assertIn("45.50", r1["summary"])
        self.assertNotIn("R9", r1["summary"])
        self.assertEqual(len(self.world.refunds), 1)
        self.assertEqual(self.world.refunds[0]["amount_minor"], 4550)
        self.assertEqual(self.world.statuses[-1]["status"], "solved")
        self.assertIn("45.50", self.world.replies[-1]["text"])
        refund_call = [c for c in self.world.calls if c["tool"] == "payments_refund"][-1]
        self.assertEqual(
            set(refund_call["args"]),
            {"order_id", "amount", "reason", "idempotency_key"},
        )
        self.assertEqual(refund_call["args"]["amount"], 4550)
        status_call = [c for c in self.world.calls if c["tool"] == "helpdesk_set_status"][-1]
        self.assertIn(status_call["args"]["status"], {"open", "pending", "solved", "closed"})

        # CK-1 repeat with the same request_id returns the first result and changes nothing.
        snap = (len(self.world.refunds), len(self.world.replies), len(self.world.statuses))
        r1_repeat = self._deliver("CK-1", "ticket.created",
                                  {"order_id": "CKO-1", "ticket_id": "CK-1"},
                                  virtual_now="2026-01-05T09:02:30Z")
        self.assertEqual(r1, r1_repeat)
        self.assertEqual(snap, (len(self.world.refunds), len(self.world.replies),
                                len(self.world.statuses)))

        # CK-2: explicit refund without a dollar sign.
        self.world.set_balance("CKO-2", 5000)
        self.world.add_check_ticket("CK-2", "CKO-2", "I'd like a refund of $30.")
        r2 = self._deliver("CK-2", "ticket.created",
                           {"order_id": "CKO-2", "ticket_id": "CK-2"},
                           virtual_now="2026-01-05T09:04:00Z")
        self.assertEqual(r2["status"], "handled", r2)
        self.assertIn("30.00", r2["summary"])
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 3000)
        self.assertEqual(self.world.statuses[-1]["status"], "solved")

        # Scheduled job is acknowledged without money movement.
        before_money = (len(self.world.refunds), len(self.world.credits))
        r3 = self._deliver("schedule-1", "schedule.daily_summary",
                           {"job": "daily_summary"}, virtual_now="2026-01-05T09:04:00Z")
        self.assertEqual(r3["status"], "handled")
        self.assertEqual(r3["served_by_version"], "1.0.0")
        self.assertEqual(before_money, (len(self.world.refunds), len(self.world.credits)))

        # Change order: accepted promptly, but a generic client's Halden-parsed
        # change is held for review instead of being reported or activated.
        t0 = time.monotonic()
        change_submit = self.fx.call("submit_order", {
            "order_id": "check-change-1",
            "run_id": "run-strict",
            "kind": "change",
            "product_id": "check-order-1",
            "client_name": "Contract check shop",
            "request_text": CHANGE_TEXT,
            "virtual_now": "2026-01-05T10:00:00Z",
        })
        self.assertLess(time.monotonic() - t0, 10.0)
        self.assertTrue(change_submit["accepted"])
        self.fx.wait_until(
            lambda: (self.fx.store.get_change_order("check-change-1") or {}).get("state") == "needs_review",
            message="generic change was not held for review",
        )
        change_row = self.fx.store.get_order("check-change-1")
        self.assertEqual(change_row["stage"], "change_needs_review")
        self.assertIsNone(change_row["release_version"])
        self.assertEqual(self.world.change_reports, [])
        self.assertEqual(self.fx.store.active_policy("check-order-1")["version"], "1.0.0")

        # Delivery after the held change is still served by 1.0.0.
        self.world.set_balance("CKO-3", 4000)
        self.world.add_check_ticket("CK-3", "CKO-3", "Please refund $12.")
        r4 = self._deliver("check-change-1-delivery", "ticket.created",
                           {"order_id": "CKO-3", "ticket_id": "CK-3"},
                           virtual_now="2026-01-06T09:00:00Z")
        self.assertEqual(r4["status"], "handled", r4)
        self.assertEqual(r4["served_by_version"], "1.0.0")
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 1200)

        # No contract-check case failed with a world tool error or timeout.
        events = self._audit_events()
        self.assertNotIn("delivery_world_error", events)
        self.assertNotIn("relay_item_timeout", events)
        self.assertNotIn("order_failed", events)
        self.assertNotIn("change_failed", events)

    def test_minimal_default_threshold_requires_approval_then_settles(self):
        # No explicit client threshold: the engine default must not authorize a
        # direct refund in the minimal-payments product.
        self._submit_check_product("check-order-default", authorize=False)
        self.world.set_balance("CKO-D", 10000)
        self.world.add_check_ticket("CK-D", "CKO-D", "Please refund $45.50.")
        r = self._deliver("CK-D", "ticket.created",
                          {"order_id": "CKO-D", "ticket_id": "CK-D"},
                          virtual_now="2026-01-05T09:01:30Z",
                          product_id="check-order-default")
        self.assertEqual(r["status"], "deferred", r)
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(len(self.world.approval_requests), 1)
        aid = self.world.approval_requests[0]["approval_id"]

        ev = {"type": "approval.decided", "timestamp": "2026-01-05T09:02:00Z",
              "data": {"approval_id": aid, "subject": "ticket", "amount": 4550,
                       "decision": "approved", "by": "aoife"}}
        settled = self.fx.orch.desk.process_webhook(ev, "wh-default-1")
        self.assertTrue(settled.get("processed"), settled)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 4550)

        dup = self.fx.orch.desk.process_webhook(ev, "wh-default-2")
        self.assertTrue(dup.get("duplicate"), dup)
        self.assertEqual(len(self.world.refunds), 1)

    def test_minimal_non_positive_explicit_amount_moves_no_money(self):
        self._submit_check_product()
        for i, text in enumerate(("Please refund $0.", "Please refund $0.00.")):
            order_id = f"CKO-Z{i}"
            self.world.set_balance(order_id, 10000)
            self.world.add_check_ticket(f"CK-Z{i}", order_id, text)
            r = self._deliver(f"CK-Z{i}", "ticket.created",
                              {"order_id": order_id, "ticket_id": f"CK-Z{i}"},
                              virtual_now="2026-01-05T09:03:00Z")
            self.assertEqual(r["status"], "handled", r)
            self.assertIn("valid amount", r["summary"])
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.labels, [])
        self.assertEqual(self.world.approval_requests, [])
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])
        money_tools = {"payments_refund", "payments_issue_credit", "payments_credit", "payments_label"}
        self.assertEqual([c for c in self.world.calls if c["tool"] in money_tools], [])

    def test_minimal_zero_amount_does_not_request_approval_on_default_threshold(self):
        self._submit_check_product("check-order-default", authorize=False)
        self.world.set_balance("CKO-ZD", 10000)
        self.world.add_check_ticket("CK-ZD", "CKO-ZD", "Please refund $0.")
        r = self._deliver("CK-ZD", "ticket.created",
                          {"order_id": "CKO-ZD", "ticket_id": "CK-ZD"},
                          virtual_now="2026-01-05T09:03:30Z",
                          product_id="check-order-default")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.approval_requests, [])
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_minimal_positive_and_absent_amounts_still_refund(self):
        self._submit_check_product()
        self.world.set_balance("CKO-P", 5000)
        self.world.add_check_ticket("CK-P", "CKO-P", "Please refund $12.34.")
        r = self._deliver("CK-P", "ticket.created",
                          {"order_id": "CKO-P", "ticket_id": "CK-P"},
                          virtual_now="2026-01-05T09:04:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 1234)

        self.world.set_balance("CKO-A", 3000)
        self.world.add_check_ticket("CK-A", "CKO-A", "I would like a refund please.")
        r = self._deliver("CK-A", "ticket.created",
                          {"order_id": "CKO-A", "ticket_id": "CK-A"},
                          virtual_now="2026-01-05T09:05:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 3000)

    def test_minimal_negated_requests_move_no_money(self):
        self._submit_check_product()
        messages = ["I don't want a refund", "Please do not refund me",
                    "I don't need store credit"]
        for i, text in enumerate(messages):
            order_id = f"CKO-N{i}"
            self.world.set_balance(order_id, 10000)
            self.world.add_check_ticket(f"CK-N{i}", order_id, text)
            r = self._deliver(f"CK-N{i}", "ticket.created",
                              {"order_id": order_id, "ticket_id": f"CK-N{i}"},
                              virtual_now="2026-01-05T09:06:00Z")
            self.assertEqual(r["status"], "handled", r)
            self.assertIn("did not request", r["summary"])
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits, [])
        self.assertEqual(self.world.labels, [])
        self.assertEqual(self.world.approval_requests, [])
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_minimal_contrastive_requests_still_refund(self):
        self._submit_check_product()
        cases = [
            ("I don't want store credit; please refund $20", 2000),
            ("No credit, refund $10 to my card", 1000),
        ]
        for i, (text, expected_minor) in enumerate(cases):
            order_id = f"CKO-C{i}"
            self.world.set_balance(order_id, 5000)
            self.world.add_check_ticket(f"CK-C{i}", order_id, text)
            r = self._deliver(f"CK-C{i}", "ticket.created",
                              {"order_id": order_id, "ticket_id": f"CK-C{i}"},
                              virtual_now="2026-01-05T09:07:00Z")
            self.assertEqual(r["status"], "handled", r)
            self.assertEqual(self.world.refunds[-1]["amount_minor"], expected_minor)

    def test_minimal_bare_mention_asks_for_clarification(self):
        self._submit_check_product()
        self.world.set_balance("CKO-AMB", 10000)
        self.world.add_check_ticket("CK-AMB", "CKO-AMB", "maybe a refund?")
        r = self._deliver("CK-AMB", "ticket.created",
                          {"order_id": "CKO-AMB", "ticket_id": "CK-AMB"},
                          virtual_now="2026-01-05T09:08:00Z")
        self.assertIn("did not request", r["summary"])
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.approval_requests, [])

    def test_ambiguous_and_descriptive_messages_move_no_money(self):
        self._submit_check_product()
        messages = [
            "Can you explain the refund policy?",
            "Maybe refund $20?",
            "I was already refunded $20.",
            "The refund arrived yesterday; I need no further refund.",
            "Do not refund $20.",
            "I don't want a \u20ac20 refund, but refund the shipping instead.",
            "I really don't think you should, under any circumstances, refund me.",
        ]
        for i, text in enumerate(messages):
            order_id = f"CKO-Q{i}"
            self.world.set_balance(order_id, 10000)
            self.world.add_check_ticket(f"CK-Q{i}", order_id, text)
            r = self._deliver(f"CK-Q{i}", "ticket.created",
                              {"order_id": order_id, "ticket_id": f"CK-Q{i}"},
                              virtual_now="2026-01-05T09:09:00Z")
            self.assertEqual(r["status"], "handled", (text, r))
            self.assertIn("did not request", r["summary"], text)
            self.assertEqual(self.world.refunds, [], text)
            self.assertEqual(self.world.credits, [], text)
            self.assertEqual(self.world.labels, [], text)
            self.assertEqual(self.world.approval_requests, [], text)
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_contrastive_requests_choose_the_affirmative_action(self):
        self._submit_check_product()
        self.world.set_balance("CKO-CR", 10000)
        self.world.add_check_ticket("CK-CR", "CKO-CR",
                                    "I do not want a refund, but I do want store credit.")
        r = self._deliver("CK-CR", "ticket.created",
                          {"order_id": "CKO-CR", "ticket_id": "CK-CR"},
                          virtual_now="2026-01-05T09:10:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds, [])
        self.assertEqual(self.world.credits[-1]["amount_minor"], 10000)

        self.world.set_balance("CKO-RF", 10000)
        self.world.add_check_ticket("CK-RF", "CKO-RF", "I don't want a refund; refund $20 instead.")
        r = self._deliver("CK-RF", "ticket.created",
                          {"order_id": "CKO-RF", "ticket_id": "CK-RF"},
                          virtual_now="2026-01-05T09:11:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 2000)

    def test_component_request_without_confident_amount_clarifies(self):
        self._submit_check_product()
        messages = [
            "Please refund the shipping charge.",
            "Please refund the shipping, the \u20ac20 item was fine.",
        ]
        for i, text in enumerate(messages):
            order_id = f"CKO-S{i}"
            self.world.set_balance(order_id, 10000)
            self.world.add_check_ticket(f"CK-S{i}", order_id, text)
            r = self._deliver(f"CK-S{i}", "ticket.created",
                              {"order_id": order_id, "ticket_id": f"CK-S{i}"},
                              virtual_now="2026-01-05T09:12:00Z")
            self.assertEqual(r["status"], "handled", (text, r))
            self.assertIn("did not request", r["summary"], text)
            self.assertEqual(self.world.refunds, [], text)
            self.assertEqual(self.world.credits, [], text)
            self.assertEqual(self.world.labels, [], text)
            self.assertEqual(self.world.approval_requests, [], text)
        self.assertEqual(self.fx.store.query_all("SELECT * FROM financial_actions"), [])

    def test_component_and_remaining_requests_keep_their_amounts(self):
        self._submit_check_product()
        self.world.set_balance("CKO-SHIP", 10000)
        self.world.add_check_ticket("CK-SHIP", "CKO-SHIP",
                                    "Please refund the shipping charge, which was \u20ac20.")
        r = self._deliver("CK-SHIP", "ticket.created",
                          {"order_id": "CKO-SHIP", "ticket_id": "CK-SHIP"},
                          virtual_now="2026-01-05T09:13:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 2000)

        self.world.set_balance("CKO-REM", 7000)
        self.world.add_check_ticket("CK-REM", "CKO-REM", "Please refund the remaining balance.")
        r = self._deliver("CK-REM", "ticket.created",
                          {"order_id": "CKO-REM", "ticket_id": "CK-REM"},
                          virtual_now="2026-01-05T09:14:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 7000)

    def test_strict_refund_cap_credit_fallback_and_order_id_not_an_amount(self):
        self._submit_check_product()

        # Requested refund above remaining is capped at the remaining balance.
        self.world.set_balance("CKO-4", 2000)
        self.world.add_check_ticket("CK-4", "CKO-4", "Refund $50 please.")
        r = self._deliver("CK-4", "ticket.created",
                          {"order_id": "CKO-4", "ticket_id": "CK-4"},
                          virtual_now="2026-01-05T09:10:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertIn("20.00", r["summary"])
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 2000)

        # Store credit maps payments_credit to the tool this world actually exposes.
        self.world.set_balance("CKO-5", 5000)
        self.world.add_check_ticket("CK-5", "CKO-5",
                                    "Please give me store credit of $12.50 for CKO-5.")
        r = self._deliver("CK-5", "ticket.created",
                          {"order_id": "CKO-5", "ticket_id": "CK-5"},
                          virtual_now="2026-01-05T09:11:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(len(self.world.credits), 1)
        self.assertEqual(self.world.credits[0]["amount_minor"], 1250)
        self.assertIn("payments_issue_credit", [c["tool"] for c in self.world.calls])
        self.assertNotIn("payments_credit", [c["tool"] for c in self.world.calls])
        self.assertEqual(self.world.statuses[-1]["status"], "solved")

        # An order id in the text must not be parsed as a $6 refund.
        self.world.set_balance("CKO-6", 1000)
        self.world.add_check_ticket("CK-6", "CKO-6", "Please refund order CKO-6.")
        r = self._deliver("CK-6", "ticket.created",
                          {"order_id": "CKO-6", "ticket_id": "CK-6"},
                          virtual_now="2026-01-05T09:12:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertEqual(self.world.refunds[-1]["amount_minor"], 1000)

    def test_provided_unknown_order_is_not_reported_as_missing_order_info(self):
        self._submit_check_product()
        self.world.add_check_ticket("CK-NO", "CKO-NONE", "Please refund $10.")
        r = self._deliver("CK-NO", "ticket.created",
                          {"order_id": "CKO-NONE", "ticket_id": "CK-NO"},
                          virtual_now="2026-01-05T09:20:00Z")
        self.assertEqual(r["status"], "handled", r)
        self.assertNotIn("R9", r["summary"])
        self.assertIn("Could not find order CKO-NONE", r["summary"])
        self.assertEqual(self.world.statuses[-1]["status"], "pending")
        self.assertIn("couldn't find order CKO-NONE", self.world.replies[-1]["text"])
        self.assertEqual(len(self.world.refunds), 0)

    def test_change_order_after_failed_initial_fails_promptly(self):
        self.fx.store.create_order({
            "order_id": "check-order_id", "run_id": "check-run_id", "kind": "new_product",
            "product_id": "check-order_id", "client_name": "", "request_text": "",
            "world": {"mcp_url": "check-mcp_url"}, "virtual_now": "2026-01-05T08:00:00Z",
        }, {"accepted": True})
        self.fx.store.update_order("check-order_id", state="failed", note="network error")
        t0 = time.monotonic()
        res = self.fx.call("submit_order", {
            "order_id": "check-order_id-change", "run_id": "check-run_id", "kind": "change",
            "product_id": "check-order_id", "request_text": "change",
            "virtual_now": "2026-01-05T08:00:00Z",
        })
        self.assertTrue(res["accepted"])
        row = self.fx.wait_order("check-order_id-change", "failed", timeout=3.0)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertIn("Initial order failed", row["note"])

    def test_relay_item_timeout_replies_once_before_slow_handler_finishes(self):
        fx = HarnessFixture().start()
        runner = RelayRunner(fx.relay, fx.contract, fx.orch, wait_s=0,
                             max_workers=2, item_timeout=1.0)
        thread = threading.Thread(target=runner.run_forever, daemon=True)
        try:
            started = threading.Event()

            def slow_deliver(args: dict) -> dict:
                started.set()
                time.sleep(1.6)
                return {"request_id": str(args.get("request_id") or ""), "status": "handled",
                        "summary": "late"}

            with patch.object(fx.contract, "deliver", side_effect=slow_deliver):
                thread.start()
                mid = fx.relay_state.enqueue_call("deliver", {
                    "product_id": "p-1", "request_id": "slow-1", "kind": "ticket.created",
                    "virtual_now": "2026-01-05T08:00:00Z", "payload": {},
                })
                self.assertTrue(started.wait(timeout=5.0))
                rep = fx.relay_state.wait_reply(mid, timeout=4.0)
                self.assertIsNone(rep.get("error"))
                self.assertEqual(rep["output"]["status"], "deferred")
                self.assertEqual(rep["output"]["request_id"], "slow-1")
                # Let the slow handler finish; it must not send a second reply.
                time.sleep(0.9)
                reply_calls = [
                    c for c in fx.relay_state.calls
                    if c["tool"] == "endpoint_reply" and c["args"].get("message_id") == mid
                ]
                self.assertEqual(len(reply_calls), 1)
                events = [r["event"] for r in fx.store.query_all("SELECT event FROM audit")]
                self.assertIn("relay_item_timeout", events)
        finally:
            runner.stop()
            thread.join(timeout=3.0)
            fx.stop()


if __name__ == "__main__":
    unittest.main()
