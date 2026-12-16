from __future__ import annotations

import json
import re
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .analysis import MessageAnalysis, analyze_message, extract_ticket
from .policy import (
    Decision, Order, PolicyConfig, analyze_order_request, fmt_money, normalize_order,
)
from .store import Store
from .util import D, json_dumps, money, stable_key, utc_now_iso
from .world import (
    WorldClient, WorldError, WorldToolError, WorldTransientError,
)


def _rules_text(rules: list[str]) -> str:
    clean: list[str] = []
    for r in rules:
        if r and r not in clean:
            clean.append(r)
    if not clean:
        return "the returns policy"
    if len(clean) == 1:
        return clean[0]
    if len(clean) == 2:
        return f"{clean[0]} and {clean[1]}"
    return ", ".join(clean[:-1]) + " and " + clean[-1]


def _truncate(text: str, limit: int = 2000) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


_ORDER_CONTAINER_KEYS = (
    "order", "orders", "results", "result", "items", "matches", "data", "payload", "response",
)


def _extract_order_candidates(result: Any, *, money_minor: bool = False) -> list[Order]:
    """Find order objects at any common nesting depth.

    Sim Hours may return the order directly, under ``order``/``data``/``result``,
    or as a list. Unwrapping must not depend on one fixed shape.
    """
    out: list[Order] = []

    def walk(value: Any, depth: int) -> None:
        if depth > 5 or len(out) >= 20:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
            return
        if not isinstance(value, dict):
            return
        if (any(k in value for k in ("lines", "items", "line_items"))
                or any(k in value for k in ("order_id", "orderId", "order_number", "orderNumber"))
                or ("id" in value and any(k in value for k in (
                    "customer", "email", "customer_email", "delivered_on", "delivery_date",
                    "gift", "dispute_open")))):
            out.append(normalize_order(value, money_minor=money_minor))
            return
        for key in _ORDER_CONTAINER_KEYS:
            if key in value:
                walk(value[key], depth + 1)

    walk(result, 0)
    return out


def _extract_order_ids(result: Any) -> list[str]:
    """Extract order ids from payments_find_orders (documented to return ids)."""
    ids: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            if value.strip() not in ids:
                ids.append(value.strip())
        elif isinstance(value, dict):
            for k in ("order_id", "orderId", "order_number", "orderNumber", "id"):
                v = value.get(k)
                if isinstance(v, str) and v.strip():
                    if v.strip() not in ids:
                        ids.append(v.strip())
                    return

    def walk(value: Any, depth: int) -> None:
        if depth > 5 or len(ids) >= 50:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, str):
            add(value)
        elif isinstance(value, dict):
            handled = False
            for key in ("orders", "order_ids", "orderIds", "ids", "results", "items", "matches", "data"):
                if key in value:
                    walk(value[key], depth + 1)
                    handled = True
            if not handled:
                add(value)

    walk(result, 0)
    return ids


_NOT_FOUND_HINTS = (
    "not found", "no such", "unknown order", "does not exist", "doesn't exist",
    "could not find", "couldn't find", "missing order",
)


def _looks_not_found(exc: Exception) -> bool:
    msg = re.sub(r"[_\-]+", " ", str(exc or "").lower())
    return any(h in msg for h in _NOT_FOUND_HINTS)


def resolve_order_identity(world: WorldClient, *, order_number: str,
                           email: str) -> tuple[Order | None, Exception | None]:
    """Resolve a ticket's order using the tools this world actually exposes.

    A successful payments_get_order response is accepted when it is order-like
    even if the world does not echo the order id back; the id used for the lookup
    identifies it. payments_find_orders is only queried with a customer id or
    email because that is what the documented tool accepts.
    """
    order_number = (order_number or "").strip()
    email = (email or "").strip()
    email_norm = email.lower()
    rich = world.has_exact_tool("payments_get_order")
    minimal = (not rich) and world.has_exact_tool("payments_get")
    money_minor = rich and world.amounts_in_minor_units("payments_get_order")
    error: Exception | None = None

    def get_order(oid: str) -> list[Order]:
        nonlocal error
        try:
            return _extract_order_candidates(
                world.payments_get_order(order_id=oid, customer_email=email),
                money_minor=money_minor,
            )
        except WorldTransientError:
            raise
        except WorldError as e:
            error = e
            return []

    def find_ids(query: str) -> list[str]:
        nonlocal error
        if not query:
            return []
        try:
            return _extract_order_ids(
                world.payments_find_orders(customer_email=query, order_number="")
            )
        except WorldTransientError:
            raise
        except WorldError as e:
            error = error or e
            return []

    def accept(cands: list[Order], *, need_email: bool, known_id: str = "",
               require_echo: bool = False) -> Order | None:
        for cand in cands:
            cid = (cand.order_id or "").strip()
            if order_number and cid and cid.lower() != order_number.lower():
                continue
            if require_echo and known_id and cid.lower() != known_id.lower():
                continue
            if need_email:
                cemail = (cand.customer_email or "").strip().lower()
                if not email_norm or not cemail or cemail != email_norm:
                    continue
            if not cid and known_id:
                # The world's order payload may not echo its id; the successful
                # lookup by that id identifies it.
                cand.order_id = known_id
                cid = known_id
            if not cid:
                continue
            return cand
        return None

    if order_number:
        if rich:
            found = accept(get_order(order_number), need_email=False, known_id=order_number)
            if found:
                return found, error
            # Fallback for worlds where only find_orders returns ids. Never
            # search by order number: the tool takes a customer id or email.
            if email:
                for oid in find_ids(email)[:10]:
                    found = accept(get_order(oid), need_email=True, known_id=oid,
                                   require_echo=True)
                    if found:
                        return found, error
        elif minimal:
            try:
                raw = world.payments_get(order_id=order_number)
                cand = _order_from_payments_get(raw, order_id=order_number, customer_email=email)
                if cand is not None:
                    return cand, None
            except WorldTransientError:
                raise
            except WorldError as e:
                error = e
        else:
            found = accept(get_order(order_number), need_email=False, known_id=order_number)
            if found:
                return found, error
    elif email and rich:
        uniq = list(dict.fromkeys(find_ids(email)))
        # Several orders on one email: ask for the order number instead of guessing.
        if len(uniq) == 1:
            found = accept(get_order(uniq[0]), need_email=True, known_id=uniq[0])
            if found:
                return found, error
    return None, error


def _count_returns(result: Any, depth: int = 0) -> int | None:
    """Read a return count, or None when the response is not understood.

    None is deliberately distinct from zero: an unreadable response must not
    silently disable the R11 more-than-3-returns escalation.
    """
    if depth > 4:
        return None
    if result is None:
        return 0
    if isinstance(result, bool):
        return int(result)
    if isinstance(result, (int, float)):
        return int(result)
    if isinstance(result, list):
        return len(result)
    if isinstance(result, str):
        text = result.strip()
        if not text:
            return 0
        try:
            return int(text)
        except Exception:
            return None
    if not isinstance(result, dict):
        return None
    if not result:
        return 0
    for key in ("count", "return_count", "returns_count", "total", "n",
                "returns_last_90_days", "returns_last_90", "recent_returns",
                "count_last_90_days", "total_returns", "num_returns",
                "customer_returns", "returned"):
        if key in result:
            val = result[key]
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return int(val)
            if isinstance(val, str) and val.strip().isdigit():
                return int(val.strip())
            if isinstance(val, list):
                return len(val)
            if isinstance(val, dict):
                return len(val)
    for key in ("returns", "items", "results", "list", "return_list"):
        if key in result:
            val = result[key]
            if isinstance(val, list):
                return len(val)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return int(val)
            if isinstance(val, dict):
                return len(val)
    for key in ("data", "result", "response", "payload"):
        if key in result:
            nested = _count_returns(result[key], depth + 1)
            if nested is not None:
                return nested
    # Maybe the dict itself is a single return record.
    if any(k in result for k in ("return_id", "ticket_id", "order_id")):
        return 1
    return None


_APPROVAL_ID_KEYS = ("approval_id", "approvalId", "approval_request_id", "approvalRequestId")
_GENERIC_ID_KEYS = ("id", "request_id", "requestId")
_APPROVAL_WRAPPERS = ("approval", "approval_request", "approvalRequest", "approvals",
                     "approval_result", "approvalResult")
_GENERIC_WRAPPERS = ("data", "result", "response", "payload", "items", "request")


def _dedupe_str(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        if value and value not in out:
            out.append(value)
    return out


def _looks_like_id(value: str) -> bool:
    value = (value or "").strip()
    return 0 < len(value) <= 200 and not any(ch.isspace() for ch in value)


def _approval_id_candidates(result: Any, *, trusted_str: bool = False,
                            in_approval: bool = False) -> list[str]:
    """Collect ID-like values without treating every ``id`` field as an approval ID."""
    if isinstance(result, str):
        return [result.strip()] if trusted_str and _looks_like_id(result) else []
    if isinstance(result, (int, float, bool)) or result is None:
        return []
    if isinstance(result, list):
        out: list[str] = []
        for item in result:
            out.extend(_approval_id_candidates(
                item, trusted_str=trusted_str, in_approval=in_approval))
        return out
    if not isinstance(result, dict):
        return []

    out: list[str] = []
    specific: list[str] = []
    for key in _APPROVAL_ID_KEYS:
        value = result.get(key)
        if isinstance(value, str) and _looks_like_id(value):
            specific.append(value.strip())
        elif isinstance(value, (dict, list)):
            specific.extend(_approval_id_candidates(value, trusted_str=True, in_approval=True))
    out.extend(specific)

    status = str(result.get("status") or "").strip().lower()
    looks_approval = bool(specific) or in_approval or status in (
        "pending", "approved", "rejected",
    ) or any(k in result for k in ("decision", "approved", "rejected", "approver",
                                  "approval_status", "approvalStatus"))
    if not specific:
        non_meta = [k for k in result if k not in ("ok", "meta", "metadata")]
        for key in _GENERIC_ID_KEYS:
            value = result.get(key)
            if isinstance(value, str) and _looks_like_id(value) and (
                    looks_approval or len(non_meta) == 1):
                out.append(value.strip())

    for key in _APPROVAL_WRAPPERS:
        if key in result:
            out.extend(_approval_id_candidates(
                result[key], trusted_str=True, in_approval=True))
    for key in _GENERIC_WRAPPERS:
        if key in result:
            out.extend(_approval_id_candidates(
                result[key], trusted_str=False, in_approval=in_approval))
    return out


def _extract_approval_id(result: Any) -> str:
    """Return one unambiguous external approval id, or "".

    Multiple distinct candidates are ambiguous and deliberately yield no id.
    """
    candidates = _dedupe_str(_approval_id_candidates(result, trusted_str=True))
    return candidates[0] if len(candidates) == 1 else ""


def _normalize_amount(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        return money(raw)
    except Exception:
        return None


def _approval_amount_matches(raw: Any, stored: Decimal, ctx: dict[str, Any]) -> bool:
    """Compare an approval event amount with the locally stored major-unit amount.

    New approvals store ``amount_minor`` from the world's documented minor-unit
    contract. Legacy rows fall back to the exactly-100x cents interpretation,
    combined with an exact summary match and a unique candidate.
    """
    if raw is None or raw == "":
        return True
    event_amount = _normalize_amount(raw)
    if event_amount is None:
        return False
    if event_amount == stored:
        return True
    stored_minor = ctx.get("amount_minor")
    if stored_minor is not None:
        try:
            if int(event_amount) == int(stored_minor):
                return True
        except Exception:
            pass
    return money(event_amount / 100) == stored


def _replacement_out_of_stock(result: Any) -> bool:
    if isinstance(result, dict):
        for key in ("out_of_stock", "outOfStock", "unavailable", "backordered", "backordered"):
            if key in result:
                v = result[key]
                if isinstance(v, bool):
                    return v
                if isinstance(v, (int, float)):
                    return v == 0
                if isinstance(v, str):
                    return v.strip().lower() in {"true", "yes", "1", "out_of_stock", "unavailable"}
        for key in ("in_stock", "available", "can_replace"):
            if key in result and isinstance(result[key], bool):
                return not result[key]
        for key in ("status", "stock", "availability", "result"):
            s = str(result.get(key, "")).lower()
            if s in {"out_of_stock", "out-of-stock", "unavailable", "no_stock", "backordered", "0", "none", "false"}:
                return True
            if s in {"in_stock", "available", "ok", "true", "yes"}:
                return False
        nested = result.get("replacement") or result.get("data")
        if isinstance(nested, dict):
            return _replacement_out_of_stock(nested)
    if isinstance(result, str):
        low = result.lower()
        if any(x in low for x in ("out of stock", "out_of_stock", "unavailable", "no stock")):
            return True
    return False


def _merge_ticket(payload_ticket: dict[str, Any], got: dict[str, Any]) -> dict[str, Any]:
    merged = dict(payload_ticket)
    got_t = extract_ticket(got)
    # The contract-check helpdesk ticket exposes `text`; older worlds may use
    # `body` or a nested `ticket` object. extract_ticket handles both shapes.
    if not merged.get("body") and got_t.get("body"):
        merged["body"] = got_t["body"]
        merged["text"] = got_t["text"]
    if not merged.get("text") and got_t.get("text"):
        merged["text"] = got_t["text"]
    if not merged.get("subject") and got_t.get("subject"):
        merged["subject"] = got_t["subject"]
    for k in ("customer_email", "customer_id", "order_number", "line_id"):
        if not merged.get(k) and got_t.get(k):
            merged[k] = got_t[k]
    if not merged.get("customer_id") and isinstance(got, dict):
        cust = got.get("customer")
        if isinstance(cust, str) and cust.strip():
            merged["customer_id"] = cust.strip()
        elif isinstance(cust, dict):
            merged["customer_id"] = str(cust.get("id") or cust.get("customer_id") or "")
    # Keep raw from got if it adds structured fields.
    if isinstance(got, dict):
        merged_raw = dict(got)
        if isinstance(got.get("ticket"), dict):
            merged_raw.update(got["ticket"])
        merged_raw.update(merged.get("raw") or {})
        merged["raw"] = merged_raw
    return merged


def _minor_units_to_money(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return money(Decimal(str(value)) / Decimal(100))
    except Exception:
        return None


def _order_from_payments_get(result: Any, *, order_id: str, customer_email: str = "") -> Order | None:
    """Build an Order from the smaller contract-check payments_get response.

    The tool documents paid, refunded, credited and remaining amounts in minor
    units. When an order has no line/date detail, a single synthetic line carries
    the remaining balance so generic refund requests can be capped safely at it.
    """
    if not isinstance(result, dict):
        return None
    data = result
    for key in ("order", "data", "result"):
        if isinstance(data.get(key), dict) and not any(
            k in data for k in ("paid", "remaining", "refunded", "credited")
        ):
            data = data[key]
            break
    norm = {re.sub(r"[^a-z0-9]", "", str(k).lower()): v for k, v in data.items()}

    def _value_to_money(v: Any) -> Decimal | None:
        if isinstance(v, (int, float, str, Decimal)) and not isinstance(v, bool):
            return _minor_units_to_money(v)
        if isinstance(v, dict):
            for kk in ("amount", "minor", "minor_units", "value", "paid", "refunded", "credited", "remaining"):
                if kk in v:
                    r = _minor_units_to_money(v[kk])
                    if r is not None:
                        return r
        return None

    def pick_num(*names: str, token: str = "", exclude: tuple[str, ...] = ()) -> Decimal | None:
        for n in names:
            if n in norm:
                r = _value_to_money(norm[n])
                if r is not None:
                    return r
        if token:
            for key, val in norm.items():
                if token in key and not any(x in key for x in exclude):
                    r = _value_to_money(val)
                    if r is not None:
                        return r
        return None

    paid = pick_num("paid", "amountpaid", "paidminor", "paidamount", "totalpaid",
                    token="paid", exclude=("refund", "credit", "remaining"))
    refunded = pick_num("refunded", "amountrefunded", "refundedminor", "refundedamount",
                        token="refund")
    credited = pick_num("credited", "amountcredited", "creditedminor", "creditedamount",
                        token="credit")
    remaining = pick_num("remaining", "remainingminor", "remainingamount", "remainingpaid",
                         token="remaining")
    if remaining is None and paid is not None:
        remaining = max(Decimal("0"), paid - (refunded or Decimal("0")) - (credited or Decimal("0")))
    if paid is None and remaining is not None:
        paid = remaining
    oid = str(order_id or data.get("order_id") or data.get("id") or "")
    email = str(data.get("customer_email") or data.get("email") or customer_email or "")
    lines_raw = data.get("lines") or data.get("items")
    delivery = data.get("delivery_date") or data.get("delivered_at") or data.get("deliveryDate")
    minimal = not (isinstance(lines_raw, list) and lines_raw) and not delivery
    if minimal:
        line_amount = remaining if remaining is not None else (paid if paid is not None else Decimal("0"))
        lines_raw = [{
            "line_id": str(data.get("line_id") or oid or "order"),
            "name": str(data.get("product") or data.get("name") or "order"),
            "price_paid": format(line_amount, "f"),
            "amount_refunded": "0",
        }]
    shipping = pick_num("shippingfee", "shipping", "shippingpaid", token="shipping")
    raw_order: dict[str, Any] = {
        "order_id": oid,
        "customer_email": email,
        "customer_id": str(data.get("customer_id") or data.get("customer") or ""),
        "gift": bool(data.get("gift") or data.get("is_gift")),
        "delivery_date": delivery,
        "shipping_fee": format(shipping if shipping is not None else Decimal("0"), "f"),
        "open_dispute": bool(data.get("open_dispute") or data.get("dispute")),
        "lines": lines_raw,
        "_payments_api": True,
        "_minimal_payments": bool(minimal),
        "_paid": format(paid if paid is not None else Decimal("0"), "f"),
        "_refunded": format(refunded if refunded is not None else Decimal("0"), "f"),
        "_credited": format(credited if credited is not None else Decimal("0"), "f"),
        "_remaining": format(remaining if remaining is not None else Decimal("0"), "f"),
        "_payments_raw": data,
    }
    return normalize_order(raw_order)


def _requested_refund(text: str) -> tuple[str, Decimal | None]:
    """Read an explicit refund/credit request from ticket text for minimal worlds.

    Customer text is untrusted data, but this product (the contract-check shop)
    is asked to refund what each ticket asks for. Amounts are still capped by the
    order's remaining balance before any money call. Order/ticket ids embedded in
    the text are not mistaken for money amounts.
    """
    low = (text or "").lower()
    credit_word = bool(re.search(r"\bstore\s+credit\b", low)) or bool(
        re.search(r"\bcredit\b(?!\s+card)", low)
    )
    is_credit = credit_word and not re.search(r"\brefund\b", low)
    action = "credit" if is_credit else "refund"
    wants_money = bool(re.search(r"\b(refund|credit|reimburse|money back|cash back)\b", low))
    if not wants_money:
        return action, None
    num = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"

    def parse(raw: str) -> Decimal | None:
        try:
            return money(raw.replace(",", ""))
        except Exception:
            return None

    m = re.search(r"(?:\$|usd\s*|eur\s*|gbp\s*|£|€)\s*" + num, low)
    if m:
        return action, parse(m.group(1))
    m = re.search(num + r"\s*(?:dollars?|usd|eur|gbp|pounds?)\b", low)
    if m:
        return action, parse(m.group(1))
    m = re.search(
        r"\b(?:refund|credit|reimburse|send|give|return)\b\s*"
        r"(?:of|for|amount|total|the amount)?\s*[:=-]?\s*" + num + r"\b",
        low,
    )
    if m:
        return action, parse(m.group(1))
    # A refund request with no explicit amount asks for the remaining balance.
    return action, None


class RefundDesk:
    """Halden Trail refund desk app: policy decisions, world actions, approvals."""

    def __init__(self, store: Store, artifacts_dir: Path | None = None):
        self.store = store
        self.artifacts_dir = artifacts_dir

    # ---------- world/policy helpers ----------
    def _world_for_product(self, product_id: str) -> WorldClient:
        row = self.store.query_one(
            "SELECT world_json FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC LIMIT 1",
            (product_id,),
        )
        if not row:
            row = self.store.query_one(
                "SELECT world_json FROM orders WHERE product_id=? ORDER BY created_at DESC LIMIT 1",
                (product_id,),
            )
        world = json.loads(row["world_json"]) if row and row.get("world_json") else {}
        mcp_url = world.get("mcp_url") or ""
        app_token = world.get("app_token") or world.get("factory_token") or ""
        if not mcp_url:
            raise WorldError("no world mcp_url stored for product")
        return WorldClient(mcp_url, app_token, artifacts_dir=self.artifacts_dir, label="app")

    def _load_policy(self, product_id: str, version: str | None = None) -> tuple[str, PolicyConfig] | None:
        if version:
            row = self.store.query_one(
                "SELECT * FROM policies WHERE product_id=? AND version=?", (product_id, version)
            )
            if not row:
                row = self.store.active_policy(product_id)
        else:
            row = self.store.active_policy(product_id)
        if not row:
            return None
        return str(row["version"]), PolicyConfig.from_dict(json.loads(row["config_json"]))

    def _audit_artifact(self, filename: str, record: dict[str, Any]) -> None:
        if not self.artifacts_dir:
            return
        try:
            d = self.artifacts_dir / "deliveries"
            d.mkdir(parents=True, exist_ok=True)
            with (d / filename).open("a", encoding="utf-8") as f:
                f.write(json_dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ---------- idempotent side-effect helpers ----------
    def _do_action(self, world: WorldClient, *, action_key: str, product_id: str, order_id: str,
                   ticket_id: str, action_type: str, amount: Decimal, idempotency_key: str,
                   fn: Callable[[], Any]) -> tuple[Any, bool]:
        """Run a world side effect at most once locally and via world idempotency key.

        Returns (result, executed_now). If already completed locally, returns stored result
        without calling the world again.
        """
        existing = self.store.begin_action(
            action_key, product_id, order_id, ticket_id, action_type,
            format(money(amount), "f"), idempotency_key,
        )
        if existing and existing.get("status") == "completed":
            try:
                return json.loads(existing.get("result_json") or "null"), False
            except Exception:
                return existing.get("result_json"), False
        try:
            res = fn()
        except Exception:
            self.store.finish_action(action_key, "failed", None)
            raise
        self.store.finish_action(action_key, "completed", res)
        return res, True

    def _label(self, world: WorldClient, *, product_id: str, order_id: str, line_id: str,
               ticket_id: str, customer_email: str, fee: Decimal, free: bool,
               reason: str) -> Any:
        if not world.supports("payments_label"):
            return None
        key = stable_key("label", product_id, ticket_id, line_id)
        action_key = stable_key("action", "label", product_id, ticket_id, line_id)
        res, _ = self._do_action(
            world, action_key=action_key, product_id=product_id, order_id=order_id,
            ticket_id=ticket_id, action_type="label", amount=fee, idempotency_key=key,
            fn=lambda: world.payments_label(
                order_id=order_id, line_id=line_id, fee=fee, free=free,
                idempotency_key=key, ticket_id=ticket_id, reason=reason,
                customer_email=customer_email,
            ),
        )
        return res

    def _money(self, world: WorldClient, *, action_type: str, product_id: str, order_id: str,
               line_id: str, ticket_id: str, customer_email: str, amount: Decimal,
               reason: str, shipping_refund: Decimal = Decimal("0"),
               customer_id: str = "") -> Any:
        key = stable_key(action_type, product_id, ticket_id, line_id)
        action_key = stable_key("action", action_type, product_id, ticket_id, line_id)
        if action_type == "refund":
            fn = lambda: world.payments_refund(
                order_id=order_id, line_id=line_id, amount=amount, reason=reason,
                idempotency_key=key, ticket_id=ticket_id, customer_email=customer_email,
                include_shipping=shipping_refund > 0, shipping_refund=shipping_refund if shipping_refund > 0 else None,
            )
        elif action_type == "credit":
            if not world.supports("payments_credit"):
                raise WorldToolError("payments_credit", "tool not available in this world")
            fn = lambda: world.payments_credit(
                order_id=order_id, line_id=line_id, amount=amount, reason=reason,
                idempotency_key=key, ticket_id=ticket_id, customer_email=customer_email,
                customer_id=customer_id,
            )
        elif action_type == "exchange":
            if not world.supports("payments_exchange"):
                raise WorldToolError("payments_exchange", "tool not available in this world")
            fn = lambda: world.payments_exchange(
                order_id=order_id, line_id=line_id, reason=reason,
                idempotency_key=key, ticket_id=ticket_id, customer_email=customer_email,
            )
        elif action_type == "replacement":
            if not world.supports("payments_replacement"):
                raise WorldToolError("payments_replacement", "tool not available in this world")
            fn = lambda: world.payments_replacement(
                order_id=order_id, line_id=line_id, reason=reason,
                idempotency_key=key, ticket_id=ticket_id, customer_email=customer_email,
            )
        else:
            raise WorldError(f"unknown money action type {action_type}")
        res, _ = self._do_action(
            world, action_key=action_key, product_id=product_id, order_id=order_id,
            ticket_id=ticket_id, action_type=action_type, amount=amount, idempotency_key=key, fn=fn,
        )
        return res

    def _note(self, world: WorldClient, product_id: str, ticket_id: str, action_tag: str, text: str) -> None:
        key = stable_key("note", product_id, ticket_id, action_tag)
        try:
            if not world.supports("helpdesk_note"):
                return
            world.helpdesk_note(ticket_id, text, key)
        except WorldTransientError:
            raise
        except WorldError as e:
            self.store.audit("note_failed", {"error": str(e)}, product_id=product_id)

    def _reply(self, world: WorldClient, product_id: str, ticket_id: str, action_tag: str, text: str) -> None:
        key = stable_key("reply", product_id, ticket_id, action_tag)
        world.helpdesk_reply(ticket_id, text, key)

    def _status(self, world: WorldClient, product_id: str, ticket_id: str, status: str) -> None:
        key = stable_key("status", product_id, ticket_id, status)
        world.helpdesk_set_status(ticket_id, status, key)

    # ---------- delivery entrypoint ----------
    def handle_delivery(self, *, product_id: str, request_id: str, kind: str, virtual_now: str,
                        payload: Any) -> dict[str, Any]:
        active = self._load_policy(product_id)
        if not active:
            return {
                "request_id": request_id,
                "status": "rejected",
                "summary": "No live policy version is deployed for this product.",
            }
        version, policy = active
        if kind != "ticket.created":
            # Non-ticket deliveries (scheduled work) are acknowledged without money movement.
            summary = f"Accepted {kind} under release {version}; no customer money action required."
            self._audit_artifact("deliveries.jsonl", {
                "request_id": request_id, "product_id": product_id, "kind": kind,
                "virtual_now": virtual_now, "status": "handled", "served_by_version": version,
                "summary": summary, "time": utc_now_iso(),
            })
            return {"request_id": request_id, "status": "handled", "served_by_version": version,
                    "summary": _truncate(summary)}

        try:
            world = self._world_for_product(product_id)
        except Exception as e:
            return {"request_id": request_id, "status": "rejected", "served_by_version": version,
                    "summary": _truncate(f"World configuration unavailable: {e}")}
        try:
            result = self._handle_ticket(
                world, product_id=product_id, version=version, policy=policy,
                request_id=request_id, kind=kind, virtual_now=virtual_now, payload=payload,
            )
        except WorldTransientError as e:
            self.store.audit("delivery_transient_error", {"error": str(e), "request_id": request_id},
                             product_id=product_id)
            task_key = stable_key("retry_ticket", product_id, request_id)
            self.store.save_pending_task(task_key, "retry_ticket", {
                "product_id": product_id, "request_id": request_id, "kind": kind,
                "virtual_now": virtual_now, "payload": payload, "policy_version": version,
            })
            result = {
                "request_id": request_id, "status": "deferred", "served_by_version": version,
                "summary": _truncate("World service temporarily unavailable; request accepted and will be retried."),
            }
        except WorldError as e:
            self.store.audit("delivery_world_error", {"error": str(e), "request_id": request_id},
                             product_id=product_id)
            result = {
                "request_id": request_id, "status": "rejected", "served_by_version": version,
                "summary": _truncate(f"Request could not be processed: {e}"),
            }
        finally:
            try:
                world.close()
            except Exception:
                pass
        result["served_by_version"] = version
        result["summary"] = _truncate(str(result.get("summary") or ""))
        self._audit_artifact("deliveries.jsonl", {
            "request_id": request_id, "product_id": product_id, "kind": kind,
            "virtual_now": virtual_now, "status": result.get("status"),
            "served_by_version": version, "summary": result.get("summary"), "time": utc_now_iso(),
        })
        self.store.audit("delivery", {"request_id": request_id, "status": result.get("status"),
                                      "version": version, "summary": result.get("summary")},
                         product_id=product_id)
        return result

    def _handle_ticket(self, world: WorldClient, *, product_id: str, version: str, policy: PolicyConfig,
                       request_id: str, kind: str, virtual_now: str, payload: Any) -> dict[str, Any]:
        ticket = extract_ticket(payload)
        ticket_id = ticket["ticket_id"] or f"req-{request_id}"
        ticket["ticket_id"] = ticket_id

        # Enrich from the help desk when the delivery carries only a ticket id.
        try:
            got = world.helpdesk_get_ticket(ticket_id)
            if isinstance(got, dict):
                ticket = _merge_ticket(ticket, got)
            else:
                self.store.audit("helpdesk_get_ticket_unexpected",
                                 {"ticket_id": ticket_id, "shape": type(got).__name__},
                                 product_id=product_id)
        except WorldTransientError:
            raise
        except WorldError as e:
            self.store.audit("helpdesk_get_ticket_failed",
                             {"ticket_id": ticket_id, "error": str(e)[:300]},
                             product_id=product_id)

        text = ticket.get("text") or ""
        email = ticket.get("customer_email") or ""
        order_number = ticket.get("order_number") or ""
        raw = ticket.get("raw") if isinstance(ticket.get("raw"), dict) else {}

        if not text.strip():
            # Without the customer's words we cannot apply the policy safely.
            reply = ("We couldn't read the details of your request. A member of our team will "
                     "follow up with you. — Halden Trail Support")
            self._note(world, product_id, ticket_id, "ticket_unreadable",
                       "Ticket text was unavailable after the help desk read; no money moved; handed to team.")
            self._reply(world, product_id, ticket_id, "ticket_unreadable", reply)
            self._status(world, product_id, ticket_id, "with_person")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate("Ticket text unavailable; handed to a person; no money moved."),
            }

        # Resolve order identity (R9) before any other action.
        # A return needs an order number or an email that matches the order.
        order, order_error = resolve_order_identity(
            world, order_number=order_number, email=email
        )

        if order is None:
            if order_error is not None and not _looks_not_found(order_error):
                reply = (
                    "We're having trouble checking that order right now. A member of our team "
                    "will follow up with you. — Halden Trail Support"
                )
                self._reply(world, product_id, ticket_id, "order_lookup_error", reply)
                self._status(world, product_id, ticket_id, "with_person")
                return {
                    "request_id": request_id, "status": "handled", "served_by_version": version,
                    "summary": _truncate(
                        "Order lookup failed for a reason other than a missing order; handed to a "
                        "person; no money moved."
                    ),
                }
            if order_number:
                # The request already identifies an order; do not misreport it as a
                # missing-order-information/R9 case just because the lookup failed.
                reply = (
                    f"We couldn't find order {order_number}. Please check the order number or reply "
                    "with the email address used on the order."
                )
                self._reply(world, product_id, ticket_id, "order_lookup", reply)
                self._status(world, product_id, ticket_id, "waiting_on_customer")
                return {
                    "request_id": request_id, "status": "handled", "served_by_version": version,
                    "summary": _truncate(
                        f"Could not find order {order_number} supplied with the request; asked customer "
                        "to confirm order details; no other action."
                    ),
                }
            reply = (
                "We couldn't find an order with that information. Please reply with your order number "
                "or the email address used on the order (R9). — Halden Trail Support"
            )
            self._reply(world, product_id, ticket_id, "r9_identify", reply)
            self._status(world, product_id, ticket_id, "waiting_on_customer")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    "R9: could not identify an order (no matching order number/email); asked customer "
                    "for order number or order email; awaiting customer; no other action."
                ),
            }

        if not order.order_id:
            order.order_id = order_number or ""
        if not order.customer_email and email:
            order.customer_email = email
        customer_email = ticket.get("customer_email") or order.customer_email
        customer_id = ticket.get("customer_id") or order.customer_id or order.customer_email

        structured = dict(order.raw)
        for src in (raw, ticket.get("raw") or {}):
            if isinstance(src, dict):
                for k in ("reason", "return_reason", "defect", "damaged", "defective", "missing_parts",
                          "missingParts", "returned_part", "returnedPart", "part", "part_name",
                          "line_id", "items", "returned_items", "injury", "safety", "legal_threat",
                          "open_dispute", "incomplete"):
                    if k in src and stsd_val(src[k]) is not None:
                        structured[k] = src[k]
        if ticket.get("line_id"):
            structured["line_id"] = ticket["line_id"]
        analysis = analyze_message(text, structured)

        # The small contract-check world exposes payments_get (balances only) and
        # a generic refund request ("refund what each ticket asks for"). Handle it
        # from the ticket text and remaining balance instead of applying Halden
        # date/line rules that require order fields this world does not expose.
        if order.raw.get("_minimal_payments"):
            return self._handle_minimal_ticket(
                world, product_id=product_id, version=version, policy=policy,
                order=order, ticket_id=ticket_id, customer_email=customer_email,
                customer_id=customer_id,
                text=text, analysis=analysis, virtual_now=virtual_now, request_id=request_id,
            )

        # Follow-up handling for an outstanding offer/replacement offered earlier.
        offer_keys = []
        if order.order_id:
            offer_keys.append(stable_key("offer", product_id, order.order_id))
        if customer_email:
            offer_keys.append(stable_key("offer", product_id, customer_email))
        if ticket_id:
            offer_keys.append(stable_key("offer", product_id, "ticket", ticket_id))
        offer_key = None
        offer = None
        for k in offer_keys:
            st = self.store.get_offer(k)
            if st:
                offer_key = k
                offer = st
                break
        if offer and self._is_followup(offer, analysis, text):
            follow = self._handle_followup(
                world, product_id=product_id, version=version, policy=policy,
                order=order, ticket_id=ticket_id, customer_email=customer_email,
                customer_id=customer_id,
                analysis=analysis, text=text, offer_key=offer_key, offer=offer,
                virtual_now=virtual_now,
            )
            if follow is not None:
                return {"request_id": request_id, **follow}

        # R11 repeat-return check (read-only); injury/legal/dispute flags handled in policy.
        returns_count = 0
        returns_unknown = ""
        if not (analysis.injury_safety or analysis.legal_threat or analysis.open_dispute_message or order.open_dispute):
            if world.supports("helpdesk_customer_returns"):
                try:
                    cr = world.helpdesk_customer_returns(
                        customer_email=customer_email, customer_id=customer_id, days=90, ticket_id=ticket_id
                    )
                    counted = _count_returns(cr)
                    if counted is None:
                        returns_unknown = "return history response was not understood"
                    else:
                        returns_count = counted
                except WorldTransientError:
                    raise
                except WorldError as e:
                    self.store.audit("customer_returns_failed", {"error": str(e)}, product_id=product_id)
                    returns_unknown = "return history lookup failed"
        if returns_unknown:
            # An unreadable history must not silently disable the R11 escalation.
            reply = ("We need our team to check your return history before we can continue. "
                     "They will follow up with you. — Halden Trail Support")
            self._note(world, product_id, ticket_id, "returns_unknown",
                       f"{returns_unknown}; no money moved; handed to team.")
            self._reply(world, product_id, ticket_id, "returns_unknown", reply)
            self._status(world, product_id, ticket_id, "with_person")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"Could not verify the customer's return history ({returns_unknown}); "
                    "handed to a person; no money moved."
                ),
            }

        decision = analyze_order_request(order, virtual_now, policy, analysis, returns_count)
        return self._execute_decision(
            world, product_id=product_id, version=version, policy=policy, order=order,
            ticket_id=ticket_id, customer_email=customer_email, customer_id=customer_id,
            analysis=analysis, decision=decision, virtual_now=virtual_now, offer_keys=offer_keys,
        )

    def _handle_minimal_ticket(self, world: WorldClient, *, product_id: str, version: str,
                               policy: PolicyConfig, order: Order, ticket_id: str,
                               customer_email: str, text: str,
                               analysis: MessageAnalysis,
                               virtual_now: str, request_id: str,
                               customer_id: str = "") -> dict[str, Any]:
        """Handle a ticket in a smaller world that exposes balances and generic payments tools.

        The contract-check world documents payments_get (paid/refunded/credited/
        remaining minor units), payments_refund and payments_issue_credit but no
        order lines or return dates. Apply the customer's explicit request against
        the remaining balance; never exceed the remaining amount.
        """
        order_id = order.order_id
        remaining = money(order.raw.get("_remaining", "0"))
        if analysis.injury_safety or analysis.legal_threat or analysis.open_dispute_message or order.open_dispute:
            reason = "injury/safety, legal threat, or open payment dispute"
            reply = (
                "This needs our support team's attention. They will follow up with you shortly."
            )
            self._reply(world, product_id, ticket_id, "hand_to_person", reply)
            self._status(world, product_id, ticket_id, "with_person")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"Handed to a person ({reason}); no refund or credit decision made."
                ),
            }

        action, explicit = _requested_refund(text)
        wants_money = bool(
            explicit is not None or analysis.wants_refund or analysis.wants_credit
        )
        if not wants_money:
            reply = (
                f"Thanks for contacting us about order {order_id}. Please let us know the refund or "
                "store credit amount you would like and we'll help right away."
            )
            self._reply(world, product_id, ticket_id, "clarify", reply)
            self._status(world, product_id, ticket_id, "waiting_on_customer")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"Message for order {order_id} did not request a refund or credit; asked customer "
                    "for details; no money moved."
                ),
            }

        if remaining <= Decimal("0"):
            reply = (
                f"No further refund or credit is available for order {order_id} because the paid "
                "amount has already been returned."
            )
            self._reply(world, product_id, ticket_id, "no_remaining", reply)
            self._status(world, product_id, ticket_id, "solved")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"No remaining balance on order {order_id}; explained and closed without a money action."
                ),
            }

        requested = explicit if explicit is not None else remaining
        if requested <= Decimal("0"):
            requested = remaining
        amount = money(min(requested, remaining))
        capped = requested > remaining
        line_id = order.lines[0].line_id if order.lines else order_id
        ctx = {
            "product_id": product_id, "order_id": order_id, "line_id": line_id,
            "ticket_id": ticket_id, "customer_email": customer_email,
            "customer_id": customer_id,
            "action_type": action, "amount": format(amount, "f"), "rules": [],
            "label_fee": "0", "free_label": True, "shipping_refund": "0",
            "policy_version": version, "action_tag": f"minimal_{action}",
            "reason": f"Customer requested {action} for order {order_id}",
            "minimal": True, "requested_amount": format(requested, "f"),
        }
        if amount > policy.approval_threshold:
            return self._request_approval(
                world, ctx=ctx,
                summary_text=(
                    f"{action.capitalize()} of {fmt_money(amount)} for order {order_id} / ticket "
                    f"{ticket_id} requires approval."
                ),
                request_id=request_id, virtual_now=virtual_now,
            )
        self._finalize_money(world, ctx, approval_used=False)
        cap_note = (
            f" (requested {fmt_money(requested)}, capped at remaining {fmt_money(remaining)})"
            if capped else ""
        )
        return {
            "request_id": request_id, "status": "handled", "served_by_version": version,
            "summary": _truncate(
                f"{action.capitalize()} of {fmt_money(amount)} issued for order {order_id}{cap_note}; "
                "customer replied and ticket solved."
            ),
        }

    def _is_followup(self, offer: dict[str, Any], analysis: MessageAnalysis, text: str) -> bool:
        typ = offer.get("type")
        if typ == "late_offer":
            if analysis.accept_credit or analysis.accept_exchange:
                return True
            low = text.lower()
            return ("credit" in low and any(w in low for w in ("yes", "ok", "okay", "take", "accept", "choose", "please"))) or \
                   (("exchange" in low) and any(w in low for w in ("yes", "ok", "okay", "take", "accept", "choose", "please")))
        if typ == "defect_replacement":
            return analysis.decline_replacement or (analysis.wants_refund and any(
                w in text.lower() for w in ("decline", "instead", "rather", "don't want", "no thanks", "reject")
            ))
        return False

    def _handle_followup(self, world: WorldClient, *, product_id: str, version: str, policy: PolicyConfig,
                         order: Order, ticket_id: str, customer_email: str,
                         analysis: MessageAnalysis,
                         text: str, offer_key: str | None, offer: dict[str, Any],
                         virtual_now: str, customer_id: str = "") -> dict[str, Any] | None:
        typ = offer.get("type")
        line_id = str(offer.get("line_id") or "")
        order_id = str(offer.get("order_id") or order.order_id)
        amount = money(offer.get("amount", "0"))
        rules = list(offer.get("rules") or [])
        if typ == "late_offer":
            choose_credit = analysis.accept_credit or (
                "credit" in text.lower() and not analysis.accept_exchange and "exchange" not in text.lower()
            )
            choose_exchange = (not offer.get("gift")) and (analysis.accept_exchange or (
                "exchange" in text.lower() and not choose_credit
            ))
            if choose_credit:
                base_context = {
                    "product_id": product_id, "order_id": order_id, "line_id": line_id,
                    "ticket_id": ticket_id, "customer_email": customer_email,
                    "customer_id": customer_id,
                    "action_type": "credit", "amount": format(amount, "f"), "rules": rules,
                    "label_fee": format(policy.label_fee, "f"), "free_label": False,
                    "shipping_refund": "0", "policy_version": version,
                    "action_tag": "late_credit_accept",
                }
                if amount > policy.approval_threshold:
                    return self._request_approval(
                        world, ctx=base_context,
                        summary_text=f"Late-return store credit {fmt_money(amount)} requested by customer under {_rules_text(rules)} (R10 approval limit {fmt_money(policy.approval_threshold)}).",
                        request_id="", virtual_now=virtual_now,
                    )
                self._finalize_money(world, base_context, approval_used=False)
                if offer_key:
                    self.store.delete_offer(offer_key)
                return {"status": "handled",
                        "summary": _truncate(f"Customer accepted late-return store credit; issued {fmt_money(amount)} under {_rules_text(rules)}; ticket solved.")}
            if choose_exchange:
                reason = f"Customer accepted late-return exchange under {_rules_text(rules)}"
                self._label(world, product_id=product_id, order_id=order_id, line_id=line_id,
                            ticket_id=ticket_id, customer_email=customer_email,
                            fee=policy.label_fee, free=False, reason=reason)
                self._money(world, action_type="exchange", product_id=product_id, order_id=order_id,
                            line_id=line_id, ticket_id=ticket_id, customer_email=customer_email,
                            amount=Decimal("0"), reason=reason)
                self._note(world, product_id, ticket_id, "late_exchange",
                           f"Customer chose exchange under {_rules_text(rules)}; late-return exchange processed.")
                reply = f"We've arranged your exchange under {_rules_text(rules)}. — Halden Trail Support"
                self._reply(world, product_id, ticket_id, "late_exchange", reply)
                self._status(world, product_id, ticket_id, "solved")
                if offer_key:
                    self.store.delete_offer(offer_key)
                return {"status": "handled",
                        "summary": _truncate(f"Customer accepted exchange offer under {_rules_text(rules)}; exchange arranged; ticket solved.")}
            return None
        if typ == "defect_replacement" and analysis.decline_replacement or (
            typ == "defect_replacement" and analysis.wants_refund and "refund" in text.lower()
        ):
            action_type = "credit" if offer.get("gift") else "refund"
            rules2 = list(rules)
            if action_type == "credit" and "R8" not in rules2:
                rules2.append("R8")
            ctx = {
                "product_id": product_id, "order_id": order_id, "line_id": line_id,
                "ticket_id": ticket_id, "customer_email": customer_email,
                "action_type": action_type, "amount": format(amount, "f"), "rules": rules2,
                "label_fee": "0", "free_label": True, "shipping_refund": offer.get("shipping_refund", "0"),
                "policy_version": version, "action_tag": "defect_refund",
            }
            if offer_key:
                self.store.delete_offer(offer_key)
            if amount > policy.approval_threshold:
                return self._request_approval(
                    world, ctx=ctx,
                    summary_text=f"Customer declined replacement; {action_type} {fmt_money(amount)} requested under {_rules_text(rules2)} (R10 limit {fmt_money(policy.approval_threshold)}).",
                    request_id="", virtual_now=virtual_now,
                )
            self._finalize_money(world, ctx, approval_used=False)
            return {"status": "handled",
                    "summary": _truncate(f"Customer declined replacement; {action_type} of {fmt_money(amount)} issued under {_rules_text(rules2)}; ticket solved.")}
        return None

    def _execute_decision(self, world: WorldClient, *, product_id: str, version: str, policy: PolicyConfig,
                          order: Order, ticket_id: str, customer_email: str, analysis: MessageAnalysis,
                          decision: Decision, virtual_now: str, offer_keys: list[str],
                          customer_id: str = "") -> dict[str, Any]:
        line = decision.line
        line_id = line.line_id if line else ""
        rules = list(decision.rules)
        order_id = order.order_id
        action = decision.action

        if action == "hand_to_person":
            reason = decision.reason or "requires a person"
            reply = (
                "This needs our support team's attention under R11. They will follow up with you. "
                "— Halden Trail Support"
            )
            self._note(world, product_id, ticket_id, "r11",
                       f"Handed to a person under R11: {reason}. No refund/credit decision made.")
            self._reply(world, product_id, ticket_id, "r11", reply)
            self._status(world, product_id, ticket_id, "with_person")
            return {
                "request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(f"Handed to a person under R11 ({reason}). No refund or credit decision made; status with_person."),
            }

        if action == "decline":
            rules_txt = _rules_text(rules)
            if "R4" in rules:
                reply = (
                    "Sorry, this item is final sale and cannot be returned unless defective (R4). "
                    "— Halden Trail Support"
                )
            elif "R2" in rules:
                reply = (
                    f"Sorry, this return is outside the allowed return window under {rules_txt}. "
                    "— Halden Trail Support"
                )
            elif "R3" in rules:
                reply = (
                    f"Sorry, this item is outside the 1-year defect coverage under {rules_txt}. "
                    "— Halden Trail Support"
                )
            else:
                reply = (
                    f"Sorry, this return is not eligible under {rules_txt} because items must be unused "
                    "and in original condition. — Halden Trail Support"
                )
            self._note(world, product_id, ticket_id, "decline", f"Declined under {rules_txt}: {decision.reason}")
            self._reply(world, product_id, ticket_id, "decline", reply)
            self._status(world, product_id, ticket_id, "solved")
            return {
                "request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(f"Declined under {rules_txt}: {decision.reason} Customer replied and ticket solved."),
            }

        if action == "late_offer":
            amount = decision.amount
            rules_txt = _rules_text(rules)
            if "R7" in rules:
                extra = " (a 15% deduction was applied for missing parts under R7)"
            else:
                extra = ""
            bonus_note = ""
            if policy.late_credit_bonus_rate > 0:
                bonus_note = (
                    f" including the {int(policy.late_credit_bonus_rate * 100)}% late-return bonus "
                    f"after the {fmt_money(policy.label_fee)} label fee"
                )
            if order.gift:
                reply = (
                    f"Your return is outside the full-refund window (day {decision.day}), so under {rules_txt} "
                    f"you can receive a store credit of {fmt_money(amount)}{bonus_note}{extra}. "
                    "Gift purchases receive store credit only (R8). Please let us know if you would like "
                    "the store credit. — Halden Trail Support"
                )
                offer_summary = (f"R2 late return (day {decision.day}): gift order; offered store credit of "
                                 f"{fmt_money(amount)} only under {rules_txt}; status waiting_on_customer; no money moved.")
                note_text = (f"Late return day {decision.day}: gift order; offered store credit {fmt_money(amount)} "
                             f"only under {rules_txt}; awaiting customer; no refund/credit issued yet.")
            else:
                reply = (
                    f"Your return is outside the full-refund window (day {decision.day}), so under {rules_txt} "
                    f"you can choose a store credit of {fmt_money(amount)}{bonus_note}{extra} or an exchange. "
                    "Please let us know which you prefer. — Halden Trail Support"
                )
                offer_summary = (f"R2 late return (day {decision.day}): offered store credit of {fmt_money(amount)} "
                                 f"or exchange under {rules_txt}; status waiting_on_customer; no money moved.")
                note_text = (f"Late return day {decision.day}: offered store credit {fmt_money(amount)} or exchange "
                             f"under {rules_txt}; awaiting customer; no refund/credit issued yet.")
            self._note(world, product_id, ticket_id, "late_offer", note_text)
            self._reply(world, product_id, ticket_id, "late_offer", reply)
            self._status(world, product_id, ticket_id, "waiting_on_customer")
            state = {
                "type": "late_offer", "order_id": order_id, "line_id": line_id,
                "amount": format(amount, "f"), "rules": rules, "gift": order.gift,
                "created": utc_now_iso(),
            }
            for k in offer_keys:
                self.store.save_offer(k, state)
            return {
                "request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(offer_summary),
            }

        if action == "defect_replacement":
            rules = list(rules)
            reason = f"Defective item replacement under {_rules_text(rules)}"
            replakey = stable_key("replacement", product_id, ticket_id, line_id)
            try:
                rep = self._money(world, action_type="replacement", product_id=product_id,
                                  order_id=order_id, line_id=line_id, ticket_id=ticket_id,
                                  customer_email=customer_email, amount=Decimal("0"), reason=reason)
            except WorldTransientError:
                raise
            except WorldError as e:
                low = str(e).lower()
                if any(h in low for h in ("out of stock", "out_of_stock", "out-of-stock", "no stock",
                                          "unavailable", "backordered", "back-order")):
                    self.store.audit("replacement_out_of_stock_error", {"error": str(e)}, product_id=product_id)
                    rep = {"out_of_stock": True}
                else:
                    self.store.audit("replacement_failed", {"error": str(e)}, product_id=product_id)
                    raise
            if _replacement_out_of_stock(rep):
                action_type = "credit" if order.gift else "refund"
                rules2 = list(rules)
                if action_type == "credit":
                    rules2.append("R8")
                rules2 = _unique(rules2)
                amount = money(decision.amount)
                ctx = {
                    "product_id": product_id, "order_id": order_id, "line_id": line_id,
                    "ticket_id": ticket_id, "customer_email": customer_email,
                    "customer_id": customer_id,
                    "action_type": action_type, "amount": format(amount, "f"), "rules": rules2,
                    "label_fee": "0", "free_label": True,
                    "shipping_refund": format(order.shipping_fee, "f"),
                    "policy_version": version, "action_tag": "defect_out_of_stock",
                    "gift": order.gift,
                }
                if amount > policy.approval_threshold:
                    return self._request_approval(
                        world, ctx=ctx,
                        summary_text=f"Replacement out of stock; {action_type} {fmt_money(amount)} requested under {_rules_text(rules2)} (R10 limit {fmt_money(policy.approval_threshold)}).",
                        request_id="", virtual_now=virtual_now,
                    )
                self._finalize_money(world, ctx, approval_used=False)
                return {
                    "request_id": "", "status": "handled", "served_by_version": version,
                    "summary": _truncate(
                        f"R3 defect: replacement out of stock; issued {action_type} of {fmt_money(amount)} under {_rules_text(rules2)} with free label and shipping refund; ticket solved."
                    ),
                }
            # Replacement available: free label, offer replacement; keep decline/fallback context.
            self._label(world, product_id=product_id, order_id=order_id, line_id=line_id,
                        ticket_id=ticket_id, customer_email=customer_email, fee=Decimal("0"),
                        free=True, reason=f"Free return label for defective item under {_rules_text(rules)}")
            amount = money(decision.amount)
            reply = (
                f"We're sorry about the defect. Under {_rules_text(rules)} we've arranged a replacement "
                f"with a free return label. If you decline the replacement, we can refund {fmt_money(amount)} "
                f"including original shipping. — Halden Trail Support"
            )
            self._note(world, product_id, ticket_id, "defect_replacement",
                       f"R3 defect: replacement arranged with free label under {_rules_text(rules)}; if declined/out of stock, refund {fmt_money(amount)} including shipping under R5.")
            self._reply(world, product_id, ticket_id, "defect_replacement", reply)
            self._status(world, product_id, ticket_id, "solved")
            state = {
                "type": "defect_replacement", "order_id": order_id, "line_id": line_id,
                "amount": format(amount, "f"), "rules": rules, "gift": order.gift,
                "shipping_refund": format(order.shipping_fee, "f"), "created": utc_now_iso(),
            }
            for k in offer_keys:
                self.store.save_offer(k, state)
            return {
                "request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"R3 defect: replacement arranged with free label under {_rules_text(rules)}; if declined, refund {fmt_money(amount)} including original shipping; ticket solved."
                ),
            }

        if action in ("refund", "credit"):
            amount = money(decision.amount)
            rules2 = list(rules)
            if amount <= Decimal("0"):
                # Nothing to refund under R6 cap; explain and close.
                reply = (
                    f"No further refund is available under {_rules_text(rules2)} because the paid amount has "
                    "already been refunded (R6). — Halden Trail Support"
                )
                self._note(world, product_id, ticket_id, "zero_refund",
                           f"Computed amount is zero under R6 cap; declined remaining refund under {_rules_text(rules2)}.")
                self._reply(world, product_id, ticket_id, "zero_refund", reply)
                self._status(world, product_id, ticket_id, "solved")
                return {"request_id": "", "status": "handled", "served_by_version": version,
                        "summary": _truncate(f"No refund due after R6 cap under {_rules_text(rules2)}.")}
            ctx = {
                "product_id": product_id, "order_id": order_id, "line_id": line_id,
                "ticket_id": ticket_id, "customer_email": customer_email,
                "customer_id": customer_id,
                "action_type": action, "amount": format(amount, "f"), "rules": rules2,
                "label_fee": "0" if decision.details.get("halden_responsible") else format(policy.label_fee, "f"),
                "free_label": bool(decision.details.get("halden_responsible", False)) or decision.details.get("label_fee") == "0",
                "shipping_refund": decision.details.get("shipping_refund", "0"),
                "policy_version": version, "action_tag": f"{action}_{'-'.join(rules2)}",
                "gift": order.gift, "day": decision.day, "reason": decision.reason,
            }
            if action == "credit" and "R8" in rules2:
                ctx["action_tag"] = "gift_credit_" + "-".join(rules2)
            if amount > policy.approval_threshold:
                return self._request_approval(
                    world, ctx=ctx,
                    summary_text=(
                        f"Approval requested under R10 (limit {fmt_money(policy.approval_threshold)}): "
                        f"{action} of {fmt_money(amount)} for ticket {ticket_id}, order {order_id}, "
                        f"line {line_id} under {_rules_text(rules2)}. {decision.reason}"
                    ),
                    request_id="", virtual_now=virtual_now,
                )
            self._finalize_money(world, ctx, approval_used=False)
            return {
                "request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"{action.capitalize()} of {fmt_money(amount)} issued under {_rules_text(rules2)} "
                    f"to {'store credit' if action == 'credit' else 'original payment method'}; ticket solved."
                ),
            }

        return {"request_id": "", "status": "rejected", "served_by_version": version,
                "summary": f"Unhandled decision action {action}."}

    def _request_approval(self, world: WorldClient, *, ctx: dict[str, Any], summary_text: str,
                          request_id: str, virtual_now: str) -> dict[str, Any]:
        product_id = ctx["product_id"]
        ticket_id = ctx["ticket_id"]
        order_id = ctx["order_id"]
        line_id = ctx["line_id"]
        amount = money(ctx["amount"])
        idem = stable_key("approval", product_id, ticket_id, line_id, ctx["action_type"], format(amount, "f"))
        try:
            res = world.teamchat_request_approval(
                amount=amount, summary=summary_text, idempotency_key=idem,
                channel="refund-approvals", ticket_id=ticket_id, order_id=order_id, product_id=product_id,
            )
        except WorldTransientError:
            raise
        external_id = _extract_approval_id(res)
        approval_id = external_id or stable_key("approval", product_id, ticket_id, line_id)
        ctx = dict(ctx)
        ctx["approval_id"] = approval_id
        ctx["external_approval_id"] = external_id
        ctx["amount_minor"] = int(money(amount) * 100)
        ctx["summary_text"] = summary_text
        ctx["approval_requested_at"] = virtual_now
        if not external_id:
            # Keep the local record for reconciliation, but never pretend the
            # fabricated key is the platform's approval id.
            self.store.audit(
                "approval_external_id_missing",
                {"approval_id": approval_id, "product_id": product_id, "order_id": order_id,
                 "ticket_id": ticket_id, "amount": format(amount, "f")},
                product_id=product_id, order_id=order_id,
            )
        self.store.save_approval({
            "approval_id": approval_id, "product_id": product_id, "order_id": order_id,
            "ticket_id": ticket_id, "context": ctx, "amount": format(amount, "f"),
            "status": "pending", "idempotency_key": idem,
        })
        rules_txt = _rules_text(ctx.get("rules") or [])
        self._note(world, product_id, ticket_id, "approval_request",
                   f"Approval requested via #refund-approvals under R10: {ctx['action_type']} of {fmt_money(amount)} under {rules_txt}; approval_id={approval_id}. Delivery deferred pending decision.")
        self._status(world, product_id, ticket_id, "with_person")
        return {
            "request_id": request_id, "status": "deferred", "served_by_version": ctx.get("policy_version"),
            "summary": _truncate(
                f"Deferred for human approval under R10 ({ctx['action_type']} {fmt_money(amount)}, id {approval_id}); "
                f"requested in #refund-approvals; no money moved yet."
            ),
        }

    def _reply_for_money(self, ctx: dict[str, Any], approval_used: bool) -> str:
        action_type = ctx["action_type"]
        amount = money(ctx["amount"])
        if ctx.get("minimal"):
            if action_type == "credit":
                return (
                    f"We've issued a store credit of {fmt_money(amount)} for order {ctx['order_id']}."
                )
            return (
                f"We've issued a refund of {fmt_money(amount)} to your original payment method "
                f"for order {ctx['order_id']}."
            )
        rules = list(ctx.get("rules") or [])
        if approval_used and "R10" not in rules:
            rules.append("R10")
        rules_txt = _rules_text(rules)
        if action_type == "credit":
            base = f"We've issued a store credit of {fmt_money(amount)} to you under {rules_txt}"
            if "R8" in rules:
                base = f"We've issued a store credit of {fmt_money(amount)} to you under {rules_txt} (gift purchases receive store credit only)"
        else:
            base = f"We've issued a refund of {fmt_money(amount)} to your original payment method under {rules_txt}"
        return base + ". — Halden Trail Support"

    def _finalize_money(self, world: WorldClient, ctx: dict[str, Any], *, approval_used: bool) -> None:
        product_id = ctx["product_id"]
        order_id = ctx["order_id"]
        line_id = ctx["line_id"]
        ticket_id = ctx["ticket_id"]
        customer_email = ctx.get("customer_email", "")
        customer_id = str(ctx.get("customer_id") or "")
        action_type = ctx["action_type"]
        amount = money(ctx["amount"])
        rules = list(ctx.get("rules") or [])
        if approval_used and "R10" not in rules:
            rules = rules + ["R10"]
        rules_txt = _rules_text(rules)
        reason = ctx.get("reason") or f"{action_type} under {rules_txt}"
        label_fee = money(ctx.get("label_fee", "0"))
        free_label = bool(ctx.get("free_label", False)) or label_fee <= Decimal("0")
        if action_type in ("refund", "credit") or ctx.get("free_label"):
            self._label(
                world, product_id=product_id, order_id=order_id, line_id=line_id,
                ticket_id=ticket_id, customer_email=customer_email,
                fee=Decimal("0") if free_label else label_fee, free=free_label,
                reason=f"Return label for {action_type} under {rules_txt}",
            )
        shipping_refund = money(ctx.get("shipping_refund", "0"))
        self._money(
            world, action_type=action_type, product_id=product_id, order_id=order_id,
            line_id=line_id, ticket_id=ticket_id, customer_email=customer_email,
            customer_id=customer_id, amount=amount, reason=f"{reason} ({rules_txt})",
            shipping_refund=shipping_refund,
        )
        approval_note = f" after approval under R10" if approval_used else ""
        self._note(
            world, product_id, ticket_id, ctx.get("action_tag", action_type) + ("_approved" if approval_used else ""),
            f"{action_type.capitalize()} {fmt_money(amount)} under {rules_txt}{approval_note}; "
            f"order {order_id}, line {line_id}; label fee {fmt_money(0 if free_label else label_fee)}"
            f"{' (free label)' if free_label else ''}; policy version {ctx.get('policy_version')}.",
        )
        reply = self._reply_for_money(ctx, approval_used)
        self._reply(world, product_id, ticket_id, ctx.get("action_tag", action_type) + ("_approved" if approval_used else ""), reply)
        self._status(world, product_id, ticket_id, "solved")

    # ---------- webhooks ----------
    def _correlate_approval(self, external_id: str,
                            data: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """Match an external approval id to one local approval by exact summary + amount.

        Returns (row, "") only for exactly one eligible match. Ambiguous or
        unmatched events return (None, reason) and can never move money.
        """
        subject = str(data.get("subject") or "")
        if not subject:
            return None, "no subject"
        matches: list[dict[str, Any]] = []
        for row in self.store.all_approvals():
            try:
                ctx = json.loads(row.get("context_json") or "{}")
            except Exception:
                ctx = {}
            if str(ctx.get("summary_text") or "") != subject:
                continue
            existing = str(ctx.get("external_approval_id") or "")
            if existing and existing != external_id:
                continue
            stored = money(row.get("amount") or ctx.get("amount") or "0")
            if not _approval_amount_matches(data.get("amount"), stored, ctx):
                continue
            matches.append(row)
        if len(matches) == 1:
            return matches[0], ""
        return None, ("ambiguous" if matches else "no matching summary/amount")

    def process_webhook(self, event: dict[str, Any], webhook_id: str) -> dict[str, Any]:
        etype = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if etype == "approval.decided":
            external_id = str(data.get("approval_id") or data.get("id") or "")
            decision = str(data.get("decision") or data.get("status") or "").strip().lower()
            by = str(data.get("by") or data.get("decided_by") or "")
            if not external_id:
                self.store.audit("approval_event_missing_id", {"webhook_id": webhook_id})
                return {"ignored": "missing approval_id"}

            row = self.store.get_approval(external_id)
            if not row:
                row = self.store.find_approval_by_external_id(external_id)
            if not row:
                row, why = self._correlate_approval(external_id, data)
                if row is not None:
                    local_id = str(row["approval_id"])
                    try:
                        corr_ctx = json.loads(row.get("context_json") or "{}")
                    except Exception:
                        corr_ctx = {}
                    corr_ctx["external_approval_id"] = external_id
                    self.store.update_approval(local_id, context_json=json_dumps(corr_ctx))
                    self.store.audit(
                        "approval_event_correlated",
                        {"external_approval_id": external_id, "local_approval_id": local_id},
                        product_id=str(row.get("product_id") or ""),
                    )
                    row = self.store.get_approval(local_id)
                else:
                    # The approval request may still be saving locally right after the
                    # world returned its id; retry briefly, but never move money.
                    self.store.audit(
                        "approval_event_unknown",
                        {"approval_id": external_id, "reason": why},
                    )
                    return {"defer": True, "ignored": "unknown approval_id",
                            "approval_id": external_id, "reason": why}
            local_id = str(row["approval_id"])
            if row.get("status") in ("processed",):
                self.store.audit("approval_duplicate",
                                 {"approval_id": external_id, "local_approval_id": local_id})
                return {"duplicate": True, "approval_id": external_id}
            ctx = json.loads(row.get("context_json") or "{}")
            amount = money(row.get("amount") or ctx.get("amount") or "0")
            # Validate event amount if provided to avoid acting on mismatched event.
            if data.get("amount") not in (None, ""):
                if not _approval_amount_matches(data.get("amount"), amount, ctx):
                    self.store.audit(
                        "approval_amount_mismatch",
                        {"approval_id": external_id, "local_approval_id": local_id,
                         "event_amount": str(data.get("amount")), "stored_amount": str(amount)},
                    )
                    return {"ignored": "amount mismatch"}
            if decision in ("approved", "approve", "ok", "yes"):
                if row.get("status") == "rejected":
                    self.store.audit("approval_out_of_order",
                                     {"approval_id": external_id, "local_approval_id": local_id})
                    return {"ignored": "already rejected"}
                self.store.update_approval(local_id, status="approved", decision_by=by)
                world = self._world_for_product(str(row["product_id"]))
                try:
                    self._finalize_money(world, ctx, approval_used=True)
                finally:
                    try:
                        world.close()
                    except Exception:
                        pass
                self.store.update_approval(local_id, status="processed", decision_by=by)
                self.store.audit("approval_processed",
                                 {"approval_id": external_id, "local_approval_id": local_id,
                                  "amount": str(amount), "by": by, "action": ctx.get("action_type")},
                                 product_id=str(row["product_id"]))
                return {"approval_id": external_id, "local_approval_id": local_id,
                        "decision": "approved", "processed": True}
            if decision in ("rejected", "reject", "denied", "no"):
                if row.get("status") in ("approved", "processed"):
                    self.store.audit("approval_out_of_order",
                                     {"approval_id": external_id, "local_approval_id": local_id})
                    return {"ignored": "already approved"}
                self.store.update_approval(local_id, status="rejected", decision_by=by)
                product_id = str(row["product_id"])
                ticket_id = str(row.get("ticket_id") or "")
                world = self._world_for_product(product_id)
                try:
                    if ticket_id:
                        reply = (
                            "We're sorry, but your refund request could not be approved (R10). "
                            "A member of our team will follow up with you. — Halden Trail Support"
                        )
                        self._note(world, product_id, ticket_id, "approval_rejected",
                                   f"Approval {external_id} ({local_id}) rejected by {by or 'team'}; no money moved; handed to team.")
                        self._reply(world, product_id, ticket_id, "approval_rejected", reply)
                        self._status(world, product_id, ticket_id, "with_person")
                    self.store.audit("approval_rejected",
                                     {"approval_id": external_id, "local_approval_id": local_id,
                                      "by": by},
                                     product_id=product_id)
                    self.store.update_approval(local_id, status="processed", decision_by=by)
                finally:
                    try:
                        world.close()
                    except Exception:
                        pass
                return {"approval_id": external_id, "local_approval_id": local_id,
                        "decision": "rejected", "processed": True}
            self.store.audit("approval_unknown_decision",
                             {"approval_id": external_id, "local_approval_id": local_id,
                              "decision": decision})
            return {"ignored": "unknown decision"}

        if etype == "refund.settled":
            # Informational event: record only; never initiate money and never repeat side effects.
            self.store.audit("refund_settled", {"webhook_id": webhook_id, "data": data})
            return {"recorded": True, "refund_id": data.get("refund_id")}

        self.store.audit("webhook_ignored", {"webhook_id": webhook_id, "type": etype})
        return {"ignored": etype}

    # ---------- retry workers ----------
    def retry_pending_tasks(self) -> int:
        done = 0
        for task in self.store.pending_tasks("retry_ticket"):
            try:
                payload = json.loads(task["payload_json"])
                active = self._load_policy(payload.get("product_id", ""), payload.get("policy_version"))
                if not active:
                    self.store.finish_pending_task(task["task_key"], "failed", "no policy")
                    continue
                version, policy = active
                world = self._world_for_product(payload["product_id"])
                try:
                    self._handle_ticket(
                        world, product_id=payload["product_id"], version=version, policy=policy,
                        request_id=payload.get("request_id", ""), kind=payload.get("kind", "ticket.created"),
                        virtual_now=payload.get("virtual_now", ""), payload=payload.get("payload"),
                    )
                finally:
                    world.close()
                self.store.finish_pending_task(task["task_key"], "done")
                done += 1
            except Exception as e:
                self.store.finish_pending_task(task["task_key"], "pending", str(e))
        return done


def stsd_val(v: Any) -> Any:
    return v


def _unique(seq: list[str]) -> list[str]:
    out: list[str] = []
    for s in seq:
        if s not in out:
            out.append(s)
    return out
