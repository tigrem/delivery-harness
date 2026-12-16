from __future__ import annotations

import json
import threading
import time
from typing import Any

from . import CONTRACT_VERSION
from .desk import RefundDesk
from .orchestrator import Orchestrator
from .store import Store
from .util import json_dumps, stable_key, utc_now_iso


class ContractValidationError(ValueError):
    pass


ALLOWED_STATES = {"queued", "discovering", "building", "testing", "deploying", "live", "failed"}
ALLOWED_STATUSES = {"handled", "deferred", "rejected"}


class FactoryContract:
    def __init__(self, store: Store, orchestrator: Orchestrator, desk: RefundDesk | None = None):
        self.store = store
        self.orchestrator = orchestrator
        self.desk = desk or orchestrator.desk
        self._req_locks: dict[str, threading.Lock] = {}
        self._req_locks_guard = threading.Lock()

    def _req_lock(self, request_id: str) -> threading.Lock:
        with self._req_locks_guard:
            lock = self._req_locks.get(request_id)
            if lock is None:
                lock = threading.Lock()
                self._req_locks[request_id] = lock
            return lock

    # ---------- tools ----------
    def describe(self) -> dict[str, Any]:
        return {
            "contract_version": CONTRACT_VERSION,
            "name": "Verified Delivery Harness - Halden Trail Refund Desk",
            "version": "1.0.0",
            "repo_url": "https://github.com/tigrem/delivery-harness",
            "harnesses": ["deterministic-python-3.14"],
            "models": [],
        }

    def submit_order(self, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise ContractValidationError("submit_order arguments must be an object")
        order_id = args.get("order_id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise ContractValidationError("order_id is required")
        order_id = order_id.strip()
        # Same order_id twice in the same run is one order; return the first response.
        existing = self.store.get_order(order_id)
        if existing:
            incoming_run = str(args.get("run_id") or "")
            existing_run = str(existing.get("run_id") or "")
            if incoming_run and existing_run and incoming_run != existing_run:
                # Order ids are only unique inside a run's harness data directory.
                # Never answer a new run with the previous run's success response.
                self.store.audit(
                    "submit_order_cross_run_collision",
                    {"order_id": order_id, "product_id": existing.get("product_id"),
                     "existing_run_id": existing_run, "incoming_run_id": incoming_run,
                     "existing_state": existing.get("state")},
                    order_id=order_id, product_id=existing.get("product_id"),
                )
                return {
                    "accepted": False,
                    "product_id": existing.get("product_id"),
                    "message": ("order_id already belongs to a different run; start the harness "
                                "with a fresh HARNESS_DATA_DIR for this run or use a new order_id"),
                }
            try:
                return json.loads(existing.get("response_json") or "{}")
            except Exception:
                return {"accepted": True, "product_id": existing.get("product_id")}
        kind = args.get("kind")
        if kind not in ("new_product", "change"):
            raise ContractValidationError("kind must be new_product or change")
        run_id = args.get("run_id")
        if run_id is None:
            run_id = ""
        request_text = args.get("request_text")
        if not isinstance(request_text, str):
            raise ContractValidationError("request_text must be a string")
        virtual_now = args.get("virtual_now")
        if not virtual_now:
            raise ContractValidationError("virtual_now is required")
        world = args.get("world")
        if world is not None and not isinstance(world, dict):
            raise ContractValidationError("world must be an object")
        world = dict(world or {})
        product_id = args.get("product_id")
        if kind == "new_product":
            if not world.get("mcp_url"):
                raise ContractValidationError("world.mcp_url is required for new_product")
            if not product_id:
                product_id = order_id
            product_id = str(product_id)
        else:
            if not product_id:
                # Fallback only if there is exactly one existing product.
                rows = self.store.query_all(
                    "SELECT DISTINCT product_id FROM orders WHERE kind='new_product' AND product_id IS NOT NULL"
                )
                if len(rows) == 1:
                    product_id = rows[0]["product_id"]
                else:
                    raise ContractValidationError("product_id is required for change")
            product_id = str(product_id)
            # Reuse stored runtime world/tokens if the change payload omits them.
            if not world.get("mcp_url") or not world.get("factory_token"):
                prior = self.store.query_one(
                    "SELECT world_json FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC LIMIT 1",
                    (product_id,),
                )
                if prior:
                    merged = json.loads(prior.get("world_json") or "{}")
                    merged.update({k: v for k, v in world.items() if v})
                    world = merged
        if not world.get("mcp_url"):
            # Contract-check change orders may not carry a world if the initial order did not either.
            prior = self.store.query_one(
                "SELECT world_json FROM orders WHERE product_id=? ORDER BY created_at DESC LIMIT 1",
                (product_id,),
            )
            if prior:
                world = json.loads(prior.get("world_json") or "{}")
        response = {
            "accepted": True,
            "product_id": product_id,
            "message": f"{kind} accepted; processing in background.",
        }
        created = self.store.create_order({
            "order_id": order_id,
            "run_id": run_id,
            "kind": kind,
            "product_id": product_id,
            "client_name": str(args.get("client_name") or ""),
            "request_text": request_text,
            "world": world,
            "virtual_now": str(virtual_now),
        }, response)
        if created:
            self.store.audit("submit_order", {"kind": kind, "product_id": product_id, "run_id": run_id},
                             order_id=order_id, product_id=product_id)
            if kind == "new_product":
                self.orchestrator.start_new_order(order_id)
            else:
                self.orchestrator.start_change_order(order_id)
        else:
            row = self.store.get_order(order_id)
            if row:
                try:
                    return json.loads(row.get("response_json") or "{}")
                except Exception:
                    pass
        return response

    def order_status(self, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise ContractValidationError("order_status arguments must be an object")
        order_id = args.get("order_id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise ContractValidationError("order_id is required")
        row = self.store.get_order(order_id.strip())
        if not row:
            return {"order_id": order_id.strip(), "state": "failed", "note": "unknown order_id"}
        state = str(row.get("state") or "queued")
        if state not in ALLOWED_STATES:
            state = "failed"
        out: dict[str, Any] = {"order_id": row["order_id"], "state": state}
        if row.get("stage"):
            out["stage"] = row["stage"]
        if row.get("note"):
            out["note"] = row["note"]
        if row.get("release_version"):
            out["release"] = str(row["release_version"])
        return out

    def deliver(self, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            raise ContractValidationError("deliver arguments must be an object")
        for field in ("product_id", "request_id", "kind", "virtual_now"):
            if not isinstance(args.get(field), str) or not args.get(field).strip():
                raise ContractValidationError(f"{field} is required")
        request_id = args["request_id"].strip()
        product_id = args["product_id"].strip()
        kind = args["kind"].strip()
        virtual_now = args["virtual_now"].strip()
        payload = args.get("payload")
        if payload is None:
            payload = {}

        with self._req_lock(request_id):
            existing = self.store.get_delivery(request_id)
            if existing and existing.get("result_json"):
                try:
                    return json.loads(existing["result_json"])
                except Exception:
                    pass
            try:
                result = self.desk.handle_delivery(
                    product_id=product_id, request_id=request_id, kind=kind,
                    virtual_now=virtual_now, payload=payload,
                )
            except Exception as e:
                # Last-resort availability guard: accept and schedule retry.
                self.store.audit("delivery_internal_error", {"request_id": request_id, "error": str(e)},
                                 product_id=product_id)
                self.store.save_pending_task(stable_key("retry_ticket", product_id, request_id),
                                             "retry_ticket", {
                                                 "product_id": product_id, "request_id": request_id,
                                                 "kind": kind, "virtual_now": virtual_now,
                                                 "payload": payload, "policy_version": None,
                                             })
                result = {
                    "request_id": request_id, "status": "deferred",
                    "summary": "Request accepted; internal retry scheduled.",
                }
            result["request_id"] = request_id
            if result.get("status") not in ALLOWED_STATUSES:
                result["status"] = "rejected"
            if result.get("summary") is None:
                result["summary"] = ""
            result["summary"] = str(result["summary"])[:2000]
            # Remove empty optional fields only if unset; keep served_by_version when known.
            if not result.get("served_by_version"):
                result.pop("served_by_version", None)
            self.store.save_delivery(request_id, product_id, kind, virtual_now, payload, result)
            return result

    def process_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments or {}
        if name == "describe":
            return self.describe()
        if name == "submit_order":
            return self.submit_order(args)
        if name == "order_status":
            return self.order_status(args)
        if name == "deliver":
            return self.deliver(args)
        raise ContractValidationError(f"unknown tool: {name}")

    def tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "describe",
                "description": "Health check: return contract version and harness identity.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "submit_order",
                "description": "Accept a new_product or change order and process it asynchronously.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "run_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["new_product", "change"]},
                        "product_id": {"type": "string"},
                        "client_name": {"type": "string"},
                        "request_text": {"type": "string"},
                        "world": {"type": "object"},
                        "virtual_now": {"type": "string"},
                        "model_gateway": {"type": ["object", "null"]},
                    },
                    "required": ["order_id", "run_id", "kind", "request_text", "virtual_now"],
                },
            },
            {
                "name": "order_status",
                "description": "Return the current state of an order.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
            {
                "name": "deliver",
                "description": "Deliver a live request to the product's live version.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "product_id": {"type": "string"},
                        "request_id": {"type": "string"},
                        "kind": {"type": "string"},
                        "virtual_now": {"type": "string"},
                        "payload": {"type": ["object", "array", "string", "number", "boolean", "null"]},
                    },
                    "required": ["product_id", "request_id", "kind", "virtual_now", "payload"],
                },
            },
        ]
