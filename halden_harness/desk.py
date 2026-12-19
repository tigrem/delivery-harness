from __future__ import annotations

import json
import re
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .analysis import (
    MessageAnalysis, REFUND_RE, affirmative_action, affirmative_match,
    affirmative_positions, analyze_message, extract_ticket,
)
from .policy import (
    Decision, MISSING_ITEM_APPROVAL, Order, PolicyConfig, SPOILED_ITEM_PHOTO_CARD_REFUND,
    analyze_order_request, find_client_rule, fmt_money, normalize_order,
)
from .product_repo import ProductRepository, canonical_product_slug
from .product_runtime import ProductRuntimeError, invoke_decide, load_pinned_product
from .store import Store
from .util import D, fmt_amount, json_dumps, money, stable_key, utc_now_iso
from .world import (
    WorldClient, WorldDiagnosticBlocked, WorldError, WorldToolError, WorldTransientError,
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


_APPROVAL_HINT_PATTERNS = {
    "ticket_id": re.compile(r"\bticket\s*(?:id)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_.:-]*)", re.I),
    "order_id": re.compile(r"\border\s*(?:id)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_.:-]*)", re.I),
    "line_id": re.compile(r"\bline\s*(?:id)?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_.:-]*)", re.I),
}


_ACTION_HINT_PATTERNS = (
    ("credit", re.compile(r"\b(?:store\s+credit|credit)\b", re.I)),
    ("refund", re.compile(r"\brefund\b", re.I)),
)


def _approval_subject_hints(subject: str) -> dict[str, str]:
    """Pull ticket/order/line identifiers out of an approval subject.

    Subjects are generated from the summary we sent to the world, so these are
    our own stable identifiers rather than arbitrary customer text.
    """
    text = str(subject or "")
    hints: dict[str, str] = {}
    for name, pattern in _APPROVAL_HINT_PATTERNS.items():
        m = pattern.search(text)
        if m:
            value = m.group(1).rstrip(".,;:")
            # Ignore ordinary prose ("in order to refund", "line item"): real
            # identifiers contain a digit, hyphen, underscore or dot.
            if re.search(r"[0-9_.-]", value):
                hints[name] = value
    if hints:
        actions = {name for name, pattern in _ACTION_HINT_PATTERNS if pattern.search(text)}
        if len(actions) == 1:
            hints["action"] = actions.pop()
    return hints


def _approval_hints_match(hints: dict[str, str], ctx: dict[str, Any],
                          row: dict[str, Any]) -> bool:
    """True when every identifier named by the event is present and agrees.

    A candidate that lacks an identifier the event provides is rejected: it is
    not enough to match a subset of the available identity evidence.
    """
    matched = False
    for name in ("ticket_id", "order_id", "line_id"):
        wanted = hints.get(name)
        if not wanted:
            continue
        have = str(ctx.get(name) or row.get(name) or "").strip()
        if not have:
            return False
        if have.lower() != wanted.lower():
            return False
        matched = True
    wanted_action = hints.get("action")
    if wanted_action:
        have_action = str(ctx.get("action_type") or "").strip().lower()
        # Action is a veto, not a standalone identity: never settle a refund
        # with a credit approval (or vice versa).
        if have_action and have_action != wanted_action:
            return False
    return matched


_CURRENCY_SYMBOLS = {"\u20ac": "EUR", "$": "USD", "\u00a3": "GBP"}
_CURRENCY_WORDS = {"eur": "EUR", "usd": "USD", "gbp": "GBP"}


def _parse_amount(raw: Any) -> tuple[Decimal | None, str, bool]:
    """(value, stated currency, has_fraction).

    Currency is "" when the value does not state one; ``has_fraction`` is true
    when the text carries a decimal fraction, which establishes major units.
    Conflicting symbols, malformed values, negatives and ambiguous comma
    decimals are rejected.
    """
    if raw is None or isinstance(raw, bool):
        return None, "", False
    if isinstance(raw, (int, float, Decimal)):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None, "", False
    if not text:
        return None, "", False
    currencies = {_CURRENCY_SYMBOLS[s] for s in _CURRENCY_SYMBOLS if s in text}
    currencies |= {_CURRENCY_WORDS[w] for w in _CURRENCY_WORDS
                   if re.search(rf"\b{w}\b", text, re.I)}
    if len(currencies) > 1:
        return None, "", False
    currency = next(iter(currencies), "")
    cleaned = text
    for symbol in _CURRENCY_SYMBOLS:
        cleaned = cleaned.replace(symbol, "")
    cleaned = re.sub(r"\b(?:EUR|USD|GBP)\b", "", cleaned, flags=re.I).strip()
    if (not cleaned or cleaned[0] in "+-"
            or (cleaned.startswith("(") and cleaned.endswith(")"))):
        return None, "", False
    if "," in cleaned:
        # Only a thousands separator is accepted; "25,00" is ambiguous.
        if not re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", cleaned):
            return None, "", False
        cleaned = cleaned.replace(",", "")
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", cleaned):
        return None, "", False
    return Decimal(cleaned), currency, "." in cleaned


def _normalize_amount(raw: Any, event_currency: str = "") -> Decimal | None:
    value, currency, _ = _parse_amount(raw)
    if value is None:
        return None
    if currency and event_currency and currency != event_currency.strip().upper():
        return None
    return value


def _approval_amount_matches(raw: Any, stored: Decimal, ctx: dict[str, Any],
                             event_currency: str = "") -> bool:
    """Compare an approval event amount and currency with the stored request.

    A currency-marked or fractional amount is a major-unit value and is never
    reinterpreted as minor units. Client-rule approvals require explicitly
    established major units: the legacy Halden integer heuristic is never used
    for them, and a missing amount fails closed.
    """
    client_rule = bool(ctx.get("client_rule_id"))
    if raw is None or raw == "":
        # approval.decided documents an amount; only legacy Halden flows keep
        # the lenient settlement of the persisted request amount.
        return not client_rule
    value, value_currency, has_fraction = _parse_amount(raw)
    if value is None:
        return False
    field_currency = str(event_currency or "").strip().upper()
    if value_currency and field_currency and value_currency != field_currency:
        return False
    effective = value_currency or field_currency
    request_currency = str(ctx.get("currency") or "").strip().upper()
    if effective and request_currency and effective != request_currency:
        return False
    if client_rule:
        # Units must be explicit; never guess major vs minor for a client rule.
        return bool(has_fraction) and value == stored
    if value == stored:
        return True
    if value_currency or has_fraction:
        return False
    stored_minor = ctx.get("amount_minor")
    if stored_minor is not None:
        try:
            if int(value) == int(stored_minor):
                return True
        except Exception:
            pass
    return money(value / 100) == stored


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


def _merge_ticket(payload_ticket: dict[str, Any], got: Any) -> dict[str, Any]:
    merged = dict(payload_ticket)
    # This is the helpdesk ticket read, so a bare ``message`` wrapper is text.
    got_t = extract_ticket(got, allow_message_wrapper=True)
    # The contract-check helpdesk ticket exposes `text`; older worlds may use
    # `body` or a nested `ticket` object. extract_ticket handles both shapes.
    if not merged.get("body") and got_t.get("body"):
        merged["body"] = got_t["body"]
        if not merged.get("text"):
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


def _structure_summary(value: Any, depth: int = 0, budget: list[int] | None = None) -> Any:
    """Describe a response's structure - types, lengths and keys, never values."""
    if budget is None:
        budget = [200]
    budget[0] -= 1
    if budget[0] < 0:
        return "truncated"
    if depth >= 3:
        return type(value).__name__
    if isinstance(value, dict):
        entries = list(value.items())[:20]
        return {
            "type": "dict",
            "keys": sorted(str(k) for k, _ in entries),
            "nested": {str(k): _structure_summary(v, depth + 1, budget)
                       for k, v in entries if isinstance(v, (dict, list))},
        }
    if isinstance(value, list):
        return {"type": "list", "len": len(value),
                "items": [_structure_summary(v, depth + 1, budget) for v in value[:3]]}
    return type(value).__name__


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


_CREDIT_INTENT_RE = re.compile(r"\b(?:store\s+credit|credit\b(?!\s+card))", re.I)
_NUM = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
_AMOUNT_RE = re.compile(
    r"(?:\$|usd\s*|eur\s*|gbp\s*|£|€)\s*" + _NUM
    + r"|" + _NUM + r"\s*(?:dollars?|usd|eur|gbp|pounds?)"
    + r"|\b(?:refund|credit|reimburse|send|give|return)\b\s*"
      r"(?:of|for|amount|total|the amount)?\s*[:=-]?\s*" + _NUM + r"\b",
    re.I,
)
_REQUEST_MARKER_RE = re.compile(
    r"\b(?:please|kindly|i(?:'d| would)? (?:like|want|need)|can you|could you|would you|"
    r"give|send|issue|process|go ahead|refund me|credit me|want|need|wants|needs|likes)\b",
    re.I,
)
_IMPERATIVE_RE = re.compile(
    r"^(?:please\s+|kindly\s+)?(?:refund|credit|reimburse|send|give|issue|process)\b", re.I)
_EXPLANATORY_RE = re.compile(
    r"\b(?:explain|explanation|clarify|wondering|want to know|question|"
    r"what (?:is|are|does|do)|how (?:does|do|is|are)|tell me about)\b", re.I)
_COMPLETED_RE = re.compile(
    r"\b(?:was|were|has been|have been|had been|already)\s+(?:already\s+)?"
    r"(?:refunded|credited|exchanged|paid|processed)\b"
    r"|\b(?:refund|credit|exchange)\s+(?:arrived|went through|was processed|has processed|"
    r"is complete|completed)\b",
    re.I,
)


def _amounts_in(text: str) -> list[Decimal]:
    out: list[Decimal] = []
    for m in _AMOUNT_RE.finditer(text or ""):
        raw = next((g for g in m.groups() if g), None)
        if raw is None:
            continue
        try:
            value = money(raw.replace(",", ""))
        except Exception:
            continue
        if value not in out:
            out.append(value)
    return out


def _sentence_bounds(text: str, index: int) -> tuple[int, int]:
    start = max(text.rfind(ch, 0, index) for ch in ".;!?") + 1
    m = re.search(r"[.;!?](?=\s|$)", text[index:])
    return start, (index + m.start() if m else len(text))


_COMPONENT_RE = re.compile(r"\b(?:shipping|postage|label|tax|fees?)\b", re.I)
_COMPONENT_DETAIL_RE = re.compile(r"^\s*(?:which|that|it)\b", re.I)


def _component_refund_amount(low: str, pos: int, clause_start: int,
                             sent_end: int) -> tuple[bool, Decimal | None]:
    """(component named, confidently associated amount).

    A component-specific request (shipping, label, tax, fee) may only use an
    amount from its own clause or from a directly descriptive clause such as
    "which was €20". An unrelated amount later in the sentence is not reused.
    """
    if not _COMPONENT_RE.search(low[clause_start:sent_end]):
        return False, None
    tail = low[pos:sent_end]
    comma = tail.find(",")
    local_end = pos + comma if comma != -1 else sent_end
    candidates = _amounts_in(low[pos:local_end])
    for segment in low[local_end:sent_end].split(","):
        if _COMPONENT_DETAIL_RE.match(segment.strip()):
            candidates.extend(_amounts_in(segment))
    unique = list(dict.fromkeys(candidates))
    return True, (unique[0] if len(unique) == 1 else None)


def _requested_refund(text: str) -> tuple[str, Decimal | None, bool]:
    """Classify a minimal-world money message as (action, amount, clear).

    ``clear`` is false for negated, completed, explanatory or ambiguous text;
    the caller must then clarify without moving money. An amount never makes an
    ambiguous message actionable on its own. Customer text stays untrusted data.
    """
    low = (text or "").lower()
    mentions: list[tuple[int, str]] = []
    for name, pattern in (("refund", REFUND_RE), ("credit", _CREDIT_INTENT_RE)):
        for pos in affirmative_positions(low, pattern):
            mentions.append((pos, name))
    mentions.sort()
    all_amounts = _amounts_in(low)
    clear: list[tuple[str, Decimal | None]] = []
    for pos, name in mentions:
        sent_start, sent_end = _sentence_bounds(low, pos)
        sentence = low[sent_start:sent_end]
        clause_start = max(
            [sent_start] + [i + 1 for i, ch in enumerate(low[sent_start:pos], sent_start)
                            if ch == ","]
        )
        clause = low[clause_start:sent_end].strip()
        imperative = bool(_IMPERATIVE_RE.match(clause))
        marker = bool(_REQUEST_MARKER_RE.search(clause))
        if not (imperative or marker):
            continue
        if _EXPLANATORY_RE.search(sentence) and not imperative:
            continue
        if _COMPLETED_RE.search(sentence) and not imperative:
            continue
        component, component_amount = _component_refund_amount(
            low, pos, clause_start, sent_end)
        if component:
            if component_amount is None:
                continue
            amount = component_amount
        else:
            scope_amounts = _amounts_in(low[pos:sent_end])
            if len(scope_amounts) > 1:
                continue
            amount = scope_amounts[0] if scope_amounts else None
            if amount is None and all_amounts:
                # An amount exists elsewhere (often a negated clause): do not
                # assume the remaining balance.
                continue
        candidate = ("credit" if name == "credit" else "refund", amount)
        if candidate not in clear:
            clear.append(candidate)
    if len(clear) == 1:
        return clear[0][0], clear[0][1], True
    return "refund", None, False


_REMEDY_RE = re.compile(r"\b(?:replace|replacement|exchange|swap)\b", re.I)


def _rich_money_block(analysis: MessageAnalysis, action: str) -> str:
    """Why a policy refund/credit must not execute, or "" when it may.

    Ticket classification only: approval settlement is a human decision and is
    handled separately.
    """
    text = analysis.raw_text or ""
    low = text.lower()
    if action == "credit":
        mentioned = bool(_CREDIT_INTENT_RE.search(low))
        affirmative = analysis.wants_credit
    else:
        mentioned = bool(REFUND_RE.search(low))
        affirmative = analysis.wants_refund
    if not mentioned:
        return ""
    if not affirmative:
        return "declined"
    _, _, clear = _requested_refund(text)
    if clear:
        return ""
    if _COMPLETED_RE.search(low):
        return "completed"
    if (_COMPONENT_RE.search(low)
            or _EXPLANATORY_RE.search(low)
            or re.search(r"\b(?:maybe|perhaps|might|unsure|not sure|policy|policies)\b", low, re.I)
            or (low.rstrip().endswith("?") and not _IMPERATIVE_RE.match(low.strip()))):
        return "ambiguous"
    return ""


_CURRENCY_AMOUNT_RE = re.compile(
    r"([\u20ac$\u00a3])\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
    r"|([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(eur|euros?|usd|dollars?|gbp|pounds?)",
    re.I,
)
_CURRENCY_CODES = {
    "\u20ac": "EUR", "$": "USD", "\u00a3": "GBP",
    "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "usd": "USD", "dollar": "USD", "dollars": "USD",
    "gbp": "GBP", "pound": "GBP", "pounds": "GBP",
}


def _tool_channel(channel: str) -> str:
    """The team-chat channel identifier sent to the world.

    The captured schema is an open string. Recorded Halden evidence showed the
    tools accept the channel without the leading '#', while the configured
    client value is kept verbatim for display and audit.
    """
    value = (channel or "").strip()
    return value[1:] if value.startswith("#") else value


def _amount_with_currency(text: str) -> tuple[Decimal | None, str]:
    """One unambiguous (amount, currency code), or (None, "") when unclear."""
    found: list[tuple[Decimal, str]] = []
    for m in _CURRENCY_AMOUNT_RE.finditer(text or ""):
        symbol = m.group(1) or m.group(4) or ""
        raw = m.group(2) or m.group(3) or ""
        code = _CURRENCY_CODES.get(symbol.lower()) or _CURRENCY_CODES.get(symbol, "")
        try:
            value = money(raw.replace(",", ""))
        except Exception:
            continue
        if code and (value, code) not in found:
            found.append((value, code))
    if len(found) == 1:
        return found[0]
    return None, ""


_BOX_ACTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "cancel": re.compile(r"\bcancel\b[^.!?]{0,30}\b(?:subscription|box|plan)\b", re.I),
    "pause": re.compile(r"\bpause\b[^.!?]{0,30}\b(?:subscription|box|deliveries?|delivery|order)\b", re.I),
    "skip": re.compile(r"\bskip\b[^.!?]{0,30}\b(?:box|week|delivery|order|subscription)\b", re.I),
    "swap": re.compile(r"\b(?:swap|change)\b[^.!?]{0,30}\b(?:meal|box|plan)\b", re.I),
    "address": re.compile(r"\b(?:update|change|correct|fix)\b[^.!?]{0,20}\baddress\b"
                          r"|\bnew address\b", re.I),
    "cutoff": re.compile(r"\b(?:move|change|update|shift|set)\b[^.!?]{0,30}\bcutoff\b"
                         r"|\bcutoff\b[^.!?]{0,30}\b(?:move|change|update)\b", re.I),
}
_BOX_ACTION_ORDER = ("cancel", "pause", "skip", "swap", "address", "cutoff")

_SUBSCRIPTION_ID_RE = re.compile(
    r"\bsubscription(?:\s+(?:id|number|#))?\s*[:#-]?\s*([A-Za-z0-9_-]*\d[A-Za-z0-9_-]*)", re.I)
_SUBSCRIPTION_KEYS = ("subscription_id", "subscriptionId", "sub_id", "subscription")
_WEEK_VALUE_RE = re.compile(
    r"\bweek\s*[:#-]?\s*([0-9]{1,3}|[0-9]{4}-W[0-9]{1,2})\b|\b([0-9]{4}-W[0-9]{1,2})\b", re.I)
_MEAL_VALUE_RE = re.compile(
    r"\b(?:swap|change)\b[^.!?]{0,50}?\bto\s+([A-Za-z0-9][A-Za-z0-9 _-]{1,60})", re.I)
_ADDRESS_VALUE_RE = re.compile(
    r"\b(?:new\s+address\s*(?:is|:)?|address\s*(?:to|is|:))\s*(.{5,300})", re.I)


def _box_actions(text: str) -> list[str]:
    return [name for name in _BOX_ACTION_ORDER
            if affirmative_match(text or "", _BOX_ACTION_PATTERNS[name])]


def _subscription_id(ticket: dict[str, Any], text: str) -> str:
    raw = ticket.get("raw") if isinstance(ticket.get("raw"), dict) else {}
    for src in (ticket, raw):
        for key in _SUBSCRIPTION_KEYS:
            value = src.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    m = _SUBSCRIPTION_ID_RE.search(text or "")
    return m.group(1) if m else ""


def _week_value(text: str) -> str:
    m = _WEEK_VALUE_RE.search(text or "")
    return (m.group(1) or m.group(2) or "") if m else ""


def _meal_value(text: str) -> str:
    m = _MEAL_VALUE_RE.search(text or "")
    if not m:
        return ""
    return re.sub(r"\s+please\b.*$", "", m.group(1), flags=re.I).strip(" .")


def _address_value(text: str) -> str:
    m = _ADDRESS_VALUE_RE.search(text or "")
    if not m:
        return ""
    value = re.sub(r"\s+please\b.*$", "", m.group(1), flags=re.I).strip(" .")
    return value if re.search(r"[A-Za-z]", value) else ""


class FinancialActionConflict(WorldError):
    """The same business action was repeated with a different amount or currency."""


def _action_line(action_key: str) -> str:
    """The line identity at the end of a stable action key."""
    return str(action_key or "").rsplit("|", 1)[-1]


def _empty_product_attribution() -> dict[str, Any]:
    return {"product_artifact_validated": False, "product_artifact_loaded": False,
            "product_entry_invoked": False, "product_decision_valid": False,
            "product_commit": "", "product_rule_id": ""}


class RefundDesk:
    """Halden Trail refund desk app: policy decisions, world actions, approvals."""

    def __init__(self, store: Store, artifacts_dir: Path | None = None, *,
                 diagnostic: bool = False, product_repos_dir: Path | None = None):
        self.store = store
        self.artifacts_dir = artifacts_dir
        self.diagnostic = diagnostic
        self.product_repos_dir = product_repos_dir

    # ---------- world/policy helpers ----------
    def _world_for_product(self, product_id: str) -> WorldClient:
        row = self.store.query_one(
            "SELECT order_id, world_json FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC LIMIT 1",
            (product_id,),
        )
        if not row:
            row = self.store.query_one(
                "SELECT order_id, world_json FROM orders WHERE product_id=? ORDER BY created_at DESC LIMIT 1",
                (product_id,),
            )
        if not row:
            raise WorldError("no world mcp_url stored for product")
        world = self.store.runtime_world(str(row["order_id"]), row.get("world_json"))
        mcp_url = world.get("mcp_url") or ""
        app_token = world.get("app_token") or world.get("factory_token") or ""
        if not mcp_url:
            raise WorldError("no world mcp_url stored for product")
        return WorldClient(mcp_url, app_token, artifacts_dir=self.artifacts_dir,
                           label="app", diagnostic=self.diagnostic)

    def _load_policy(self, product_id: str, version: str | None = None
                     ) -> tuple[str, PolicyConfig, str, str, list[dict[str, Any]]] | None:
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
        try:
            record = json.loads(row["config_json"] or "{}")
        except Exception:
            record = {}
        if not isinstance(record, dict):
            record = {}
        # Rows written before the profile was persisted are Halden-era records.
        profile = str(record.get("client_profile") or "halden")
        threshold_source = str(record.get("approval_threshold_source") or "engine-default")
        client_rules = record.get("client_rules") if isinstance(record.get("client_rules"), list) else []
        return (str(row["version"]), PolicyConfig.from_dict(record), profile, threshold_source,
                client_rules)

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

    def _log_shape(self, surface: str, value: Any, product_id: str = "") -> None:
        """Diagnostic-only structure logging: keys and types, never values."""
        if not self.diagnostic:
            return
        self.store.audit("diagnostic_shape",
                         {"surface": surface, "structure": _structure_summary(value)},
                         product_id=product_id)

    # ---------- idempotent side-effect helpers ----------
    def _do_action(self, world: WorldClient, *, action_key: str, product_id: str, order_id: str,
                   ticket_id: str, action_type: str, amount: Decimal, idempotency_key: str,
                   claim_key: str = "",
                   fn: Callable[[], Any]) -> tuple[Any, bool]:
        """Run a world side effect at most once locally and via world idempotency key.

        Returns (result, executed_now). If already completed locally, returns stored result
        without calling the world again.
        """
        if self.diagnostic:
            self.store.audit("diagnostic_action_blocked", {"action_type": action_type},
                             product_id=product_id, order_id=order_id)
            raise WorldDiagnosticBlocked(f"{action_type}: blocked in diagnostic mode")
        if action_type in ("refund", "credit"):
            line = _action_line(action_key)
            for other in self.store.query_all(
                    "SELECT action_key, action_type, amount FROM financial_actions "
                    "WHERE product_id=? AND ticket_id=? AND action_type IN ('refund','credit') "
                    "AND action_type<>? AND status IN ('completed','pending')",
                    (product_id, ticket_id, action_type)):
                if _action_line(str(other.get("action_key") or "")) != line:
                    continue
                self.store.audit(
                    "financial_action_conflict",
                    {"action_type": action_type,
                     "other_action_type": other.get("action_type"),
                     "other_amount": other.get("amount"),
                     "reason": "cross_action"},
                    product_id=product_id, order_id=order_id,
                )
                raise FinancialActionConflict(
                    f"{ticket_id} already has a {other.get('action_type')} action; "
                    f"refusing a second {action_type}"
                )
            if claim_key:
                # Atomic gate: a primary-key insert, not a read-then-write.
                if self.store.claim_financial_action(claim_key, action_key, action_type) == "conflict":
                    self.store.audit(
                        "financial_action_conflict",
                        {"action_type": action_type, "reason": "cross_action_claim"},
                        product_id=product_id, order_id=order_id,
                    )
                    raise FinancialActionConflict(
                        f"{ticket_id} already has a money action; refusing a second {action_type}"
                    )
        existing = self.store.begin_action(
            action_key, product_id, order_id, ticket_id, action_type,
            format(money(amount), "f"), idempotency_key,
        )
        if existing:
            stored_amount = money(existing.get("amount") or "0")
            same_key = str(existing.get("idempotency_key") or "") == idempotency_key
            if stored_amount != money(amount) or not same_key:
                # The same business action with a different amount or currency is
                # a conflict, never a second financial action.
                self.store.audit(
                    "financial_action_conflict",
                    {"action_type": action_type,
                     "stored_amount": format(stored_amount, "f"),
                     "requested_amount": format(money(amount), "f"),
                     "same_idempotency_key": same_key},
                    product_id=product_id, order_id=order_id,
                )
                raise FinancialActionConflict(
                    f"{action_type} for ticket {ticket_id} was already recorded with a "
                    "different amount or currency"
                )
            if existing.get("status") == "completed":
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
               customer_id: str = "", currency: str = "") -> Any:
        currency = (currency or "").strip().upper()
        if currency:
            # Currency is part of the repeat key so a changed currency is a
            # conflict on the same business action, not a new action.
            key = stable_key(action_type, product_id, ticket_id, line_id, currency)
        else:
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
            ticket_id=ticket_id, action_type=action_type, amount=amount, idempotency_key=key,
            claim_key=stable_key("money_business", product_id, ticket_id, line_id), fn=fn,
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
    def _release_commit(self, product_id: str, version: str) -> str:
        """The product commit recorded for a served release, or ""."""
        row = self.store.query_one(
            "SELECT record_json FROM releases WHERE product_id=? AND version=?",
            (product_id, version),
        )
        if not row:
            return ""
        try:
            record = json.loads(row.get("record_json") or "{}")
        except Exception:
            return ""
        provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
        return str(provenance.get("commit_sha") or record.get("commit_sha") or "")

    def _logical_delivery_key(self, product_id: str, version: str, kind: str,
                              payload: Any) -> str:
        """Stable key for the same logical ticket across new transport request ids."""
        if kind != "ticket.created":
            return ""
        ticket = extract_ticket(payload)
        ticket_id = str(ticket.get("ticket_id") or "")
        order_id = str(ticket.get("order_number") or "")
        if not ticket_id and not order_id:
            return ""
        # Scoped by policy version so a release invalidates old decisions.
        return stable_key("logical_delivery", product_id, version, kind, order_id, ticket_id)

    def handle_delivery(self, *, product_id: str, request_id: str, kind: str, virtual_now: str,
                        payload: Any) -> dict[str, Any]:
        self._log_shape(f"delivery:{kind}", payload, product_id)
        active = self._load_policy(product_id)
        if not active:
            return {
                "request_id": request_id,
                "status": "rejected",
                "served_by_commit": "",
                "summary": "No live policy version is deployed for this product.",
            }
        version, policy, client_profile, threshold_source, client_rules = active
        served_commit = self._release_commit(product_id, version)
        logical_key = self._logical_delivery_key(product_id, version, kind, payload)
        if logical_key:
            prior = self.store.get_logical_decision(logical_key)
            if prior and str(prior.get("policy_version") or "") == version:
                try:
                    cached = json.loads(prior.get("result_json") or "{}")
                except Exception:
                    cached = {}
                if cached.get("status") in ("handled", "rejected"):
                    cached["redelivery_reused"] = True
                    self.store.audit(
                        "delivery_redelivery_reused",
                        {"request_id": request_id, "prior_request_id": prior.get("request_id")},
                        product_id=product_id,
                    )
                    return cached
        if kind != "ticket.created":
            if kind == "schedule.packing_report":
                result = self._handle_packing_report(
                    product_id=product_id, version=version, payload=payload,
                    request_id=request_id,
                )
                result.setdefault("served_by_version", version)
                result.setdefault("served_by_commit", served_commit)
                return result
            # Non-ticket deliveries (scheduled work) are acknowledged without money movement.
            summary = f"Accepted {kind} under release {version}; no customer money action required."
            self._audit_artifact("deliveries.jsonl", {
                "request_id": request_id, "product_id": product_id, "kind": kind,
                "virtual_now": virtual_now, "status": "handled", "served_by_version": version,
                "served_by_commit": served_commit, "summary": summary, "time": utc_now_iso(),
            })
            return {"request_id": request_id, "status": "handled", "served_by_version": version,
                    "served_by_commit": served_commit, "summary": _truncate(summary)}

        try:
            world = self._world_for_product(product_id)
        except Exception as e:
            return {"request_id": request_id, "status": "rejected", "served_by_version": version,
                    "summary": _truncate(f"World configuration unavailable: {e}")}
        try:
            result = self._handle_ticket(
                world, product_id=product_id, version=version, policy=policy,
                client_profile=client_profile, approval_threshold_source=threshold_source,
                client_rules=client_rules,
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
        result["served_by_commit"] = served_commit
        result["summary"] = _truncate(str(result.get("summary") or ""))
        self._audit_artifact("deliveries.jsonl", {
            "request_id": request_id, "product_id": product_id, "kind": kind,
            "virtual_now": virtual_now, "status": result.get("status"),
            "served_by_version": version, "served_by_commit": served_commit,
            "summary": result.get("summary"), "time": utc_now_iso(),
        })
        self.store.audit("delivery", {"request_id": request_id, "status": result.get("status"),
                                      "version": version, "commit": served_commit,
                                      "summary": result.get("summary")},
                         product_id=product_id)
        if logical_key and result.get("status") in ("handled", "rejected"):
            self.store.save_logical_decision(logical_key, product_id, request_id, version, result)
        return result

    def _handle_ticket(self, world: WorldClient, *, product_id: str, version: str, policy: PolicyConfig,
                       client_profile: str, approval_threshold_source: str,
                       client_rules: list[dict[str, Any]],
                       request_id: str, kind: str, virtual_now: str, payload: Any) -> dict[str, Any]:
        ticket = extract_ticket(payload)
        ticket_id = ticket["ticket_id"] or f"req-{request_id}"
        ticket["ticket_id"] = ticket_id

        # Enrich from the help desk when the delivery carries only a ticket id.
        got: Any = None
        try:
            got = world.helpdesk_get_ticket(ticket_id)
            self._log_shape("helpdesk_get_ticket", got, product_id)
            if isinstance(got, (dict, str)):
                ticket = _merge_ticket(ticket, got)
            else:
                self.store.audit("helpdesk_get_ticket_unexpected",
                                 {"ticket_id": ticket_id, "shape": type(got).__name__,
                                  "structure": _structure_summary(got)},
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
            if got is not None:
                # Bounded structure only: never the customer's words.
                self.store.audit("helpdesk_ticket_text_missing",
                                 {"ticket_id": ticket_id, "shape": type(got).__name__,
                                  "structure": _structure_summary(got)},
                                 product_id=product_id)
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

        # Box-desk actions (subscription, address, kitchen) are not refunds and are
        # routed before order and refund policy.
        box_analysis = analyze_message(text, raw)
        if not (box_analysis.injury_safety or box_analysis.legal_threat
                or box_analysis.open_dispute_message):
            box_result = self._handle_box_actions(
                world, product_id=product_id, version=version, ticket=ticket,
                ticket_id=ticket_id, text=text,
            )
            if box_result is not None:
                return box_result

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
                approval_threshold_source=approval_threshold_source,
                client_rules=client_rules,
                order=order, ticket_id=ticket_id, customer_email=customer_email,
                customer_id=customer_id,
                text=text, analysis=analysis, virtual_now=virtual_now, request_id=request_id,
            )

        if client_profile != "halden":
            # No client-specific rules were established for this product. The
            # Halden engine defaults must never move money for such a client.
            reason = ("No client-specific rules were established for this product; "
                      "the refund engine defaults are not authorized to move money.")
            reply = ("Thanks for reaching out. This request needs a member of our support team, "
                     "who will follow up with you. No refund has been issued.")
            self._note(world, product_id, ticket_id, "generic_rules_unavailable",
                       f"{reason} Handed to team; no money moved.")
            self._reply(world, product_id, ticket_id, "generic_rules_unavailable", reply)
            self._status(world, product_id, ticket_id, "with_person")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    "Generic client without established rules: handed to a person; no money moved."
                ),
            }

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
                               policy: PolicyConfig, approval_threshold_source: str,
                               client_rules: list[dict[str, Any]],
                               order: Order, ticket_id: str,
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

        if analysis.missing_item:
            return self._handle_missing_item(
                world, product_id=product_id, version=version, order=order,
                ticket_id=ticket_id, customer_email=customer_email, customer_id=customer_id,
                text=text, virtual_now=virtual_now, request_id=request_id,
                client_rules=client_rules,
            )

        if analysis.spoiled_item and find_client_rule(client_rules, SPOILED_ITEM_PHOTO_CARD_REFUND):
            return self._handle_spoiled_item(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
            )

        action, explicit, clear = _requested_refund(text)
        if not clear:
            reply = (
                f"Thanks for contacting us about order {order_id}. If you would like a refund or "
                "store credit, please reply with the amount and we'll help right away."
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

        if explicit is not None and explicit <= Decimal("0"):
            # An explicitly supplied non-positive amount is not a request for the
            # whole balance: ask for a valid amount and move no money.
            reply = (
                f"Thanks for contacting us about order {order_id}. Please reply with the "
                "positive refund or store credit amount you would like and we'll help right away."
            )
            self._reply(world, product_id, ticket_id, "invalid_amount", reply)
            self._status(world, product_id, ticket_id, "waiting_on_customer")
            return {
                "request_id": request_id, "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"Requested amount for order {order_id} was not positive; asked the customer "
                    "for a valid amount; no money moved."
                ),
            }
        requested = explicit if explicit is not None else remaining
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
            "approval_threshold_source": approval_threshold_source,
        }
        # An engine-default limit is not client authorization: without an
        # explicitly established threshold, any money action needs approval.
        effective_threshold = (policy.approval_threshold
                               if approval_threshold_source == "client" else Decimal("0"))
        if amount > effective_threshold:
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

    def _minimal_stop(self, world: WorldClient, *, product_id: str, version: str,
                      ticket_id: str, action_tag: str, reply: str, note: str,
                      status: str, summary: str) -> dict[str, Any]:
        self._note(world, product_id, ticket_id, action_tag, note)
        self._reply(world, product_id, ticket_id, action_tag, reply)
        self._status(world, product_id, ticket_id, status)
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(summary)}

    def _dispatch_missing_item(self, *, product_id: str, version: str, amount: Decimal,
                               currency: str, client_rules: list[dict[str, Any]]
                               ) -> tuple[Any, dict[str, Any]]:
        """Invoke the pinned product decision when it can be verified.

        Load failures leave attribution false; an invoked-but-invalid decision
        is reported so the caller can fail closed.
        """
        attribution = _empty_product_attribution()
        if not self.product_repos_dir:
            return None, attribution
        try:
            row = self.store.query_one(
                "SELECT record_json FROM releases WHERE product_id=? AND version=?",
                (product_id, version))
            if not row:
                raise ProductRuntimeError("no release record for the served version")
            record = json.loads(row.get("record_json") or "{}")
            provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
            identity = str(provenance.get("product_identity") or "")
            commit = str(provenance.get("commit_sha") or "")
            digest = str(provenance.get("content_sha256") or "")
            if not identity or not commit or not digest:
                raise ProductRuntimeError("release provenance is incomplete")
            if identity != canonical_product_slug(self.store, product_id):
                raise ProductRuntimeError("release identity does not match the served product")
            policy_row = self.store.query_one(
                "SELECT config_json FROM policies WHERE product_id=? AND version=?",
                (product_id, version))
            stored_rules = json.loads(
                (policy_row or {}).get("config_json") or "{}").get("client_rules") or []
            repo = ProductRepository(self.product_repos_dir, identity)
            pinned = load_pinned_product(
                repo, version=version, commit=commit, identity=identity,
                expected_rules=stored_rules if isinstance(stored_rules, list) else [],
                expected_digest=digest,
                cache_root=self.store.db_path.parent / "product-runtime",
            )
        except Exception as e:
            self.store.audit("product_dispatch_failed",
                             {"stage": "load", "error_type": type(e).__name__},
                             product_id=product_id)
            return None, attribution
        attribution["product_artifact_validated"] = True
        attribution["product_artifact_loaded"] = True
        attribution["product_commit"] = pinned.commit
        attempt = invoke_decide(pinned, {
            "kind": "missing_item", "amount": format(amount, "f"),
            "currency": currency, "product_id": product_id,
            "policy_version": version,
        })
        attribution["product_entry_invoked"] = attempt.invoked
        if attempt.decision is None:
            self.store.audit("product_dispatch_failed",
                             {"stage": "decision_invalid" if attempt.invoked else "invoke",
                              "error_type": attempt.error[:80],
                              "product_commit": pinned.commit},
                             product_id=product_id)
            return None, attribution
        decision = attempt.decision
        rule = find_client_rule(client_rules, MISSING_ITEM_APPROVAL)
        if rule is None or decision.rule_id != rule.rule_id:
            self.store.audit("product_dispatch_failed",
                             {"stage": "decision", "error_type": "rule_mismatch",
                              "product_commit": pinned.commit},
                             product_id=product_id)
            return None, attribution
        if decision.approval_required is True:
            trusted_channel = str(rule.approval_channel)
            if str(decision.approval_channel or "") != trusted_channel:
                self.store.audit("product_dispatch_failed",
                                 {"stage": "decision", "error_type": "channel_mismatch",
                                  "product_commit": pinned.commit},
                                 product_id=product_id)
                return None, attribution
        attribution["product_decision_valid"] = True
        attribution["product_rule_id"] = decision.rule_id
        return decision, attribution

    def _handle_missing_item(self, world: WorldClient, *, product_id: str, version: str,
                             order: Order, ticket_id: str, customer_email: str,
                             customer_id: str, text: str, virtual_now: str,
                             request_id: str,
                             client_rules: list[dict[str, Any]]) -> dict[str, Any]:
        rule = find_client_rule(client_rules, MISSING_ITEM_APPROVAL)
        if rule is None:
            return self._minimal_stop(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action_tag="missing_item_no_rule",
                reply=("Thanks for reporting a missing item. A member of our team will review it "
                       "and follow up with you."),
                note=("Missing-item claim but no reviewed client rule is installed; no money "
                      "moved; handed to team."),
                status="with_person",
                summary=("Missing-item claim without a reviewed client rule; handed to a person; "
                         "no money moved."),
            )
        amount, currency = _amount_with_currency(text)
        if amount is None or not currency or currency != rule.currency:
            return self._minimal_stop(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action_tag="missing_item_amount_unknown",
                reply=("Thanks for reporting a missing item. Please tell us which item is missing "
                       f"and its value in {rule.currency}, and a team member will help."),
                note=("Missing-item claim without a trustworthy amount/currency; no money moved; "
                      "asked the customer."),
                status="waiting_on_customer",
                summary=("Missing-item amount or currency could not be established; asked the "
                         "customer; no money moved."),
            )
        attribution = _empty_product_attribution()
        if self.product_repos_dir:
            product, attribution = self._dispatch_missing_item(
                product_id=product_id, version=version, amount=amount, currency=currency,
                client_rules=client_rules,
            )
            if not attribution["product_decision_valid"]:
                invalid = attribution["product_entry_invoked"]
                return {**self._minimal_stop(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action_tag=("missing_item_product_invalid" if invalid
                                else "missing_item_product_unavailable"),
                    reply=("Thanks for reporting a missing item. A member of our team will review it "
                           "and follow up with you."),
                    note=("Pinned product decision was invalid; no money moved; handed to team."
                          if invalid else
                          "Pinned product release could not be validated; no money moved; handed to team."),
                    status="with_person",
                    summary=(("Missing-item product decision was invalid; handed to a person; "
                              "no money moved.") if invalid else
                             ("Missing-item product release could not be validated; handed to a person; "
                              "no money moved.")),
                ), **attribution}
            if product.approval_required is not True:
                return {**self._minimal_stop(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action_tag="missing_item_product_no_approval",
                    reply=("Thanks for reporting a missing item. A member of our team will review "
                           "the details and follow up with you."),
                    note=("Pinned product decision did not require approval; no money moved; "
                          "handed to team."),
                    status="with_person",
                    summary=("Missing-item product decision did not authorize an approval; "
                             "handed to a person; no money moved."),
                ), **attribution}
            approval_channel = str(product.approval_channel)
        else:
            # Documented legacy compatibility: no pinned product is configured.
            self.store.audit("product_dispatch_skipped", {"reason": "not_configured"},
                             product_id=product_id)
            if amount <= rule.threshold:
                return {**self._minimal_stop(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action_tag="missing_item_review",
                    reply=("Thanks for reporting a missing item. A member of our team will review the "
                           "details and follow up with you."),
                    note=(f"Missing-item claim of {fmt_amount(amount, rule.currency)} is at or "
                          f"below the {fmt_amount(rule.threshold, rule.currency)} approval "
                          "threshold; no approval rule applies and no refund eligibility is established; "
                          "handed to team."),
                    status="with_person",
                    summary=("Missing-item claim at or below the approval threshold; no approval "
                             "requested and no money moved; handed to a person."),
                ), **attribution}
            approval_channel = rule.approval_channel
        order_id = order.order_id
        line_id = order.lines[0].line_id if order.lines else order_id
        ctx = {
            "product_id": product_id, "order_id": order_id, "line_id": line_id,
            "ticket_id": ticket_id, "customer_email": customer_email,
            "customer_id": customer_id,
            "action_type": "refund", "amount": format(amount, "f"), "rules": [],
            "label_fee": "0", "free_label": True, "shipping_refund": "0",
            "policy_version": version, "action_tag": "missing_item_refund",
            "reason": (f"Missing-item refund of {fmt_amount(amount, rule.currency)} "
                       f"for order {order_id}"),
            "minimal": True, "client_rule_id": rule.rule_id,
            "currency": rule.currency, "currency_symbol": rule.currency_symbol,
            "skip_label": True,
        }
        result = self._request_approval(
            world, ctx=ctx,
            summary_text=(
                f"Missing-item refund of {fmt_amount(amount, rule.currency)} for order "
                f"{order_id} / ticket {ticket_id} requires approval in {approval_channel}."
            ),
            request_id=request_id, virtual_now=virtual_now, channel=approval_channel,
        )
        return {**result, **attribution}

    def _handle_spoiled_item(self, world: WorldClient, *, product_id: str, version: str,
                             ticket_id: str) -> dict[str, Any]:
        """Spoiled-item claim with a photo-based card-refund rule.

        No world tool or documented ticket field exposes photo evidence, so the
        condition cannot be evaluated. Never issue store credit (or a refund)
        from an unverified photo claim.
        """
        return self._minimal_stop(
            world, product_id=product_id, version=version, ticket_id=ticket_id,
            action_tag="spoiled_photo_unverified",
            reply=("Thanks for reporting a spoiled item. A member of our team will review your "
                   "report and any photo you sent, and follow up with you."),
            note=("Spoiled-item claim under a photo-based card-refund rule; photo evidence cannot "
                  "be retrieved or verified with the available tools; no money moved; handed to team."),
            status="with_person",
            summary=("Spoiled-item photo condition could not be verified; handed to a person; "
                     "no money moved."),
        )

    def _handle_box_actions(self, world: WorldClient, *, product_id: str, version: str,
                            ticket: dict[str, Any], ticket_id: str,
                            text: str) -> dict[str, Any] | None:
        actions = _box_actions(text)
        if not actions:
            return None
        if len(actions) > 1:
            return self._box_clarify(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action="multiple",
                reply=("Please confirm one change at a time - for example skip, pause, "
                       "cancel, swap or an address update."),
            )
        action = actions[0]
        if action == "cutoff":
            return self._box_unsupported(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action,
            )
        if action == "address":
            order_id = str(ticket.get("order_number") or "")
            address = _address_value(text)
            if not order_id or not address:
                return self._box_clarify(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action=action,
                    reply="Please send the order number and the full new delivery address.",
                )
            try:
                world.orders_get(order_id=order_id)
            except WorldTransientError:
                raise
            except WorldError as e:
                return self._box_failed(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action=action, tool="orders_get", error_type=type(e).__name__,
                )
            key = stable_key("box", "address", product_id, order_id, address)
            return self._box_execute(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool="orders_update_address",
                fn=lambda: world.orders_update_address(
                    order_id=order_id, address=address, idempotency_key=key),
                reply=f"We've updated the delivery address for order {order_id}.",
                summary=f"Address update for order {order_id} completed.",
            )

        subscription_id = _subscription_id(ticket, text)
        if not subscription_id:
            return self._box_clarify(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action,
                reply="Please include your subscription id so we can make that change.",
            )
        if action == "cancel":
            key = stable_key("box", "cancel", product_id, subscription_id)
            return self._box_execute(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool="subscription_cancel",
                fn=lambda: world.subscription_cancel(
                    subscription_id=subscription_id, idempotency_key=key),
                reply="We've cancelled your subscription.",
                summary="Subscription cancellation completed.",
            )
        if action == "skip":
            week = _week_value(text)
            if not week:
                return self._box_clarify(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action=action,
                    reply="Which week should we skip? Please reply with the week number.",
                )
            key = stable_key("box", "skip", product_id, subscription_id, week)
            return self._box_execute(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool="subscription_skip",
                fn=lambda: world.subscription_skip(
                    subscription_id=subscription_id, week=week, idempotency_key=key),
                reply=f"We've skipped your box for week {week}.",
                summary=f"Subscription box skipped for week {week}.",
            )
        if action == "pause":
            until_week = _week_value(text)
            if not until_week:
                return self._box_clarify(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action=action,
                    reply="Until which week should we pause your subscription?",
                )
            key = stable_key("box", "pause", product_id, subscription_id, until_week)
            return self._box_execute(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool="subscription_pause",
                fn=lambda: world.subscription_pause(
                    subscription_id=subscription_id, until_week=until_week,
                    idempotency_key=key),
                reply=f"We've paused your subscription until week {until_week}.",
                summary=f"Subscription paused until week {until_week}.",
            )
        if action == "swap":
            meal = _meal_value(text)
            if not meal:
                return self._box_clarify(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    action=action,
                    reply="Which meal would you like in your next box?",
                )
            key = stable_key("box", "swap", product_id, subscription_id, meal)
            return self._box_execute(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool="subscription_swap",
                fn=lambda: world.subscription_swap(
                    subscription_id=subscription_id, meal=meal, idempotency_key=key),
                reply=f"We've swapped your next box's meal to {meal}.",
                summary=f"Next box meal swapped to {meal}.",
            )
        return None

    def _box_execute(self, world: WorldClient, *, product_id: str, version: str,
                     ticket_id: str, action: str, tool: str, fn: Any, reply: str,
                     summary: str) -> dict[str, Any]:
        try:
            fn()
        except WorldTransientError:
            raise
        except WorldError as e:
            return self._box_failed(
                world, product_id=product_id, version=version, ticket_id=ticket_id,
                action=action, tool=tool, error_type=type(e).__name__,
            )
        self.store.audit("box_action_completed", {"action": action, "tool": tool},
                         product_id=product_id)
        self._reply(world, product_id, ticket_id, f"box_{action}", reply)
        self._status(world, product_id, ticket_id, "solved")
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(summary)}

    def _box_failed(self, world: WorldClient, *, product_id: str, version: str,
                    ticket_id: str, action: str, tool: str,
                    error_type: str) -> dict[str, Any]:
        self.store.audit("box_action_failed",
                         {"action": action, "tool": tool, "error_type": error_type},
                         product_id=product_id)
        reply = ("We couldn't complete that change right now. A member of our team will "
                 "follow up with you.")
        self._reply(world, product_id, ticket_id, f"box_{action}_failed", reply)
        self._status(world, product_id, ticket_id, "with_person")
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"{action.capitalize()} could not be completed; handed to a person; "
                    "no refund or credit issued."
                )}

    def _box_clarify(self, world: WorldClient, *, product_id: str, version: str,
                     ticket_id: str, action: str, reply: str) -> dict[str, Any]:
        self.store.audit("box_action_clarify", {"action": action}, product_id=product_id)
        self._reply(world, product_id, ticket_id, f"box_{action}_clarify", reply)
        self._status(world, product_id, ticket_id, "waiting_on_customer")
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    f"{action.capitalize()} request needs more information; asked the customer; "
                    "no money moved."
                )}

    def _box_unsupported(self, world: WorldClient, *, product_id: str, version: str,
                         ticket_id: str, action: str) -> dict[str, Any]:
        self.store.audit("box_action_unsupported",
                         {"action": action, "capability": "schedule cutoff update"},
                         product_id=product_id)
        reply = ("Thanks for reaching out. Changes to the packing schedule need our operations "
                 "team; they will follow up with you.")
        self._reply(world, product_id, ticket_id, f"box_{action}_unsupported", reply)
        self._status(world, product_id, ticket_id, "with_person")
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    "Packing-cutoff change has no documented schedule-write tool; handed to a "
                    "person; no change claimed."
                )}

    def _handle_packing_report(self, *, product_id: str, version: str, payload: Any,
                               request_id: str) -> dict[str, Any]:
        week = ""
        if isinstance(payload, dict):
            week = str(payload.get("week") or "").strip()
        if not week:
            self.store.audit("packing_report_missing_week", {"request_id": request_id},
                             product_id=product_id)
            return {"request_id": request_id, "status": "handled",
                    "served_by_version": version,
                    "summary": _truncate("Packing report delivery had no week; nothing was filed.")}
        world = None
        try:
            world = self._world_for_product(product_id)
            cutoffs: Any = None
            try:
                cutoffs = world.kitchen_get_cutoffs()
            except WorldError as e:
                self.store.audit("packing_report_cutoffs_failed",
                                 {"request_id": request_id, "error_type": type(e).__name__},
                                 product_id=product_id)
            summary = f"Packing report for {week}."
            if cutoffs is not None:
                summary += f" Kitchen cutoffs: {json_dumps(cutoffs)[:1500]}"
            key = stable_key("packing_report", product_id, week)
            world.kitchen_file_packing_report(week=week, summary=summary,
                                              idempotency_key=key)
            self.store.audit("packing_report_filed",
                             {"request_id": request_id, "week": week},
                             product_id=product_id)
            return {"request_id": request_id, "status": "handled",
                    "served_by_version": version,
                    "summary": _truncate(f"Filed packing report for {week}.")}
        except WorldError as e:
            self.store.audit("packing_report_failed",
                             {"request_id": request_id, "week": week,
                              "error_type": type(e).__name__},
                             product_id=product_id)
            return {"request_id": request_id, "status": "handled",
                    "served_by_version": version,
                    "summary": _truncate(
                        f"Could not file the packing report for {week}; handed to a person.")}
        finally:
            if world:
                try:
                    world.close()
                except Exception:
                    pass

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
            low = text.lower()
            credit_mentioned = affirmative_match(low, _CREDIT_INTENT_RE)
            exchange_mentioned = affirmative_action(text, "exchange")
            choose_credit = analysis.accept_credit or (
                credit_mentioned and not analysis.accept_exchange and not exchange_mentioned
            )
            choose_exchange = (not offer.get("gift")) and (analysis.accept_exchange or (
                exchange_mentioned and not choose_credit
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
        if typ == "defect_replacement" and analysis.wants_refund and (
            analysis.decline_replacement or "refund" in text.lower()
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

    def _stop_rich_money(self, world: WorldClient, *, product_id: str, version: str,
                         ticket_id: str, reason: str,
                         analysis: MessageAnalysis) -> dict[str, Any]:
        """Answer a refund/credit decision that the customer did not actually request."""
        remedy = affirmative_match(analysis.raw_text or "", _REMEDY_RE)
        if reason == "ambiguous":
            reply = ("I want to make sure I get this right. Please confirm whether you want a "
                     "refund or another remedy, and the amount if you have one.")
            status = "waiting_on_customer"
            summary = "Refund intent was ambiguous; asked the customer to clarify; no money moved."
        elif remedy:
            reply = ("This needs our support team to arrange the remedy you asked for. They will "
                     "follow up with you. No refund has been issued.")
            status = "with_person"
            summary = ("Customer declined a refund and requested another remedy; handed to a person; "
                       "no money moved.")
        elif reason == "completed":
            reply = ("Our records show this was already refunded, so no new refund was issued. "
                     "A team member will follow up if anything is still missing.")
            status = "with_person"
            summary = "Customer referenced a completed refund; no new refund issued; handed to a person."
        else:
            reply = ("Understood - no refund will be issued. If you would like a replacement or "
                     "exchange instead, just let us know.")
            status = "waiting_on_customer"
            summary = "Customer declined a refund; acknowledged; no money moved."
        self._note(world, product_id, ticket_id, f"rich_intent_{reason}", f"{reply} ({summary})")
        self._reply(world, product_id, ticket_id, f"rich_intent_{reason}", reply)
        self._status(world, product_id, ticket_id, status)
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(summary)}

    def _stop_replacement(self, world: WorldClient, *, product_id: str, version: str,
                          ticket_id: str) -> dict[str, Any]:
        """Handle an explicit replacement refusal without sending or refunding."""
        reply = ("Understood - we won't send a replacement. A member of our support team will "
                 "follow up with you about the best option.")
        self._note(world, product_id, ticket_id, "replacement_declined",
                   "Customer explicitly declined the replacement; no replacement, label or money "
                   "action; handed to team.")
        self._reply(world, product_id, ticket_id, "replacement_declined", reply)
        self._status(world, product_id, ticket_id, "with_person")
        return {"request_id": "", "status": "handled", "served_by_version": version,
                "summary": _truncate(
                    "Customer declined the replacement; handed to a person; no replacement, "
                    "label or money action."
                )}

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
            if analysis.decline_replacement and not analysis.wants_refund:
                # Explicit refusal with no affirmative alternative remedy.
                return self._stop_replacement(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                )
            replakey = stable_key("replacement", product_id, ticket_id, line_id)
            rep: Any = None
            if not analysis.decline_replacement:
                reason = f"Defective item replacement under {_rules_text(rules)}"
                try:
                    rep = self._money(world, action_type="replacement", product_id=product_id,
                                      order_id=order_id, line_id=line_id, ticket_id=ticket_id,
                                      customer_email=customer_email, amount=Decimal("0"),
                                      reason=reason)
                except WorldTransientError:
                    raise
                except WorldError as e:
                    low = str(e).lower()
                    if any(h in low for h in ("out of stock", "out_of_stock", "out-of-stock",
                                              "no stock", "unavailable", "backordered",
                                              "back-order")):
                        self.store.audit("replacement_out_of_stock_error", {"error": str(e)},
                                         product_id=product_id)
                        rep = {"out_of_stock": True}
                    else:
                        self.store.audit("replacement_failed", {"error": str(e)},
                                         product_id=product_id)
                        raise
            if analysis.decline_replacement or _replacement_out_of_stock(rep):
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
            blocked = _rich_money_block(analysis, action)
            if blocked:
                return self._stop_rich_money(
                    world, product_id=product_id, version=version, ticket_id=ticket_id,
                    reason=blocked, analysis=analysis,
                )
            amount = money(decision.amount)
            # Respect an amount clearly attached to the affirmative request, but
            # never exceed what the policy would refund.
            _, requested_amount, requested_clear = _requested_refund(analysis.raw_text or "")
            if requested_clear and requested_amount is not None and requested_amount > 0:
                amount = min(amount, money(requested_amount))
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
                          request_id: str, virtual_now: str,
                          channel: str | None = None) -> dict[str, Any]:
        product_id = ctx["product_id"]
        ticket_id = ctx["ticket_id"]
        order_id = ctx["order_id"]
        line_id = ctx["line_id"]
        amount = money(ctx["amount"])
        configured_channel = (channel or "").strip()
        if ctx.get("client_rule_id"):
            if not re.fullmatch(r"#?[A-Za-z0-9][A-Za-z0-9_-]{0,199}", configured_channel):
                # A client rule without a usable channel must not fall back to
                # the Halden approval channel.
                return self._minimal_stop(
                    world, product_id=product_id,
                    version=str(ctx.get("policy_version") or ""),
                    ticket_id=ticket_id, action_tag="approval_channel_invalid",
                    reply=("Thanks for your patience. This request needs a member of our support "
                           "team; no refund has been issued."),
                    note=("Client rule has no valid approval channel; no approval requested; "
                          "no money moved; handed to team."),
                    status="with_person",
                    summary=("Client-rule approval channel was missing or invalid; handed to a "
                             "person; no money moved."),
                )
            target_channel = configured_channel
        else:
            target_channel = configured_channel or "refund-approvals"
        tool_channel = _tool_channel(target_channel)
        idem = stable_key("approval", product_id, ticket_id, line_id, ctx["action_type"], format(amount, "f"))
        try:
            res = world.teamchat_request_approval(
                amount=amount, summary=summary_text, idempotency_key=idem,
                channel=tool_channel, ticket_id=ticket_id, order_id=order_id, product_id=product_id,
            )
        except WorldTransientError:
            raise
        external_id = _extract_approval_id(res)
        approval_id = external_id or stable_key("approval", product_id, ticket_id, line_id)
        ctx = dict(ctx)
        ctx["approval_id"] = approval_id
        ctx["external_approval_id"] = external_id
        ctx["approval_channel"] = target_channel
        ctx["approval_tool_channel"] = tool_channel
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
        if ctx.get("client_rule_id"):
            display = fmt_amount(amount, ctx.get("currency"))
            self._note(world, product_id, ticket_id, "approval_request",
                       f"Approval requested in {target_channel} for {ctx['action_type']} of "
                       f"{display} (client rule {ctx['client_rule_id']}); approval_id={approval_id}. "
                       "Delivery deferred pending decision.")
            summary = (f"Deferred for approval in {target_channel} ({ctx['action_type']} {display}, "
                       f"id {approval_id}); no money moved yet.")
        else:
            rules_txt = _rules_text(ctx.get("rules") or [])
            self._note(world, product_id, ticket_id, "approval_request",
                       f"Approval requested via #refund-approvals under R10: {ctx['action_type']} of {fmt_money(amount)} under {rules_txt}; approval_id={approval_id}. Delivery deferred pending decision.")
            summary = (
                f"Deferred for human approval under R10 ({ctx['action_type']} {fmt_money(amount)}, id {approval_id}); "
                f"requested in #refund-approvals; no money moved yet."
            )
        self._status(world, product_id, ticket_id, "with_person")
        return {
            "request_id": request_id, "status": "deferred", "served_by_version": ctx.get("policy_version"),
            "summary": _truncate(summary),
        }

    def _reply_for_money(self, ctx: dict[str, Any], approval_used: bool) -> str:
        action_type = ctx["action_type"]
        amount = money(ctx["amount"])
        if ctx.get("client_rule_id"):
            display = fmt_amount(amount, ctx.get("currency"))
            if action_type == "credit":
                return f"We've issued a store credit of {display} for order {ctx['order_id']}."
            return (f"We've issued a refund of {display} to your original payment method for "
                    f"order {ctx['order_id']}.")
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
        if (not ctx.get("skip_label")
                and (action_type in ("refund", "credit") or ctx.get("free_label"))):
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
            shipping_refund=shipping_refund, currency=str(ctx.get("currency") or ""),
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
        """Match an external approval id to one local approval.

        Exact summary + amount is tried first. If the subject's policy wording
        drifted (for example the approval was re-requested after a change), the
        ticket/order/line identifiers embedded in the subject plus the amount are
        used. Only approvals that can still receive a decision are considered:
        a terminal row must never shadow a pending one. Returns (row, "") only
        for exactly one eligible match.
        """
        subject = str(data.get("subject") or "")
        if not subject:
            return None, "no subject"
        event_amount = data.get("amount")
        hints = _approval_subject_hints(subject)
        exact: list[dict[str, Any]] = []
        hinted: list[dict[str, Any]] = []
        for row in self.store.all_approvals():
            if str(row.get("status") or "pending") in ("processed", "rejected"):
                continue
            try:
                ctx = json.loads(row.get("context_json") or "{}")
            except Exception:
                ctx = {}
            existing = str(ctx.get("external_approval_id") or "")
            if existing and existing != external_id:
                continue
            stored = money(row.get("amount") or ctx.get("amount") or "0")
            if not _approval_amount_matches(
                    event_amount, stored, ctx,
                    str(data.get("currency") or data.get("currency_code") or "")):
                continue
            if str(ctx.get("summary_text") or "") == subject:
                exact.append(row)
            elif event_amount not in (None, "") and hints and _approval_hints_match(hints, ctx, row):
                hinted.append(row)
        matches = exact or hinted
        if len(matches) == 1:
            return matches[0], ""
        return None, ("ambiguous" if matches else "no matching summary/amount")

    def _approval_settlement_error(self, row: dict[str, Any], ctx: dict[str, Any],
                                   external_id: str = "") -> str:
        """Why an approved event may not settle, or "" when the context is consistent.

        A webhook saying "approved" is evidence of a decision, not permission to
        bypass the harness's authorization context.
        """
        product_id = str(row.get("product_id") or ctx.get("product_id") or "")
        if not product_id:
            return "missing product"
        ctx_product = str(ctx.get("product_id") or "")
        if ctx_product and ctx_product != product_id:
            return "product mismatch"
        row_order = str(row.get("order_id") or "")
        ctx_order = str(ctx.get("order_id") or "")
        if row_order and ctx_order and row_order != ctx_order:
            return "order mismatch"
        row_ticket = str(row.get("ticket_id") or "")
        ctx_ticket = str(ctx.get("ticket_id") or "")
        if row_ticket and ctx_ticket and row_ticket != ctx_ticket:
            return "ticket mismatch"
        ctx_external = str(ctx.get("external_approval_id") or "")
        if external_id and ctx_external and ctx_external != external_id:
            return "external approval id mismatch"
        action = str(ctx.get("action_type") or "")
        if action not in ("refund", "credit", "exchange", "replacement"):
            return "missing or unknown action"
        row_amount = money(row.get("amount") or "0")
        ctx_amount = money(ctx.get("amount") or "0")
        if row_amount != ctx_amount:
            return "amount mismatch"
        if action in ("refund", "credit") and row_amount <= Decimal("0"):
            return "non-positive amount"
        version = str(ctx.get("policy_version") or "")
        if not version:
            return "missing policy version"
        policy_row = self.store.query_one(
            "SELECT * FROM policies WHERE product_id=? AND version=?", (product_id, version))
        if not policy_row:
            return "policy version not found"
        try:
            record = json.loads(policy_row.get("config_json") or "{}")
        except Exception:
            record = {}
        profile = str(record.get("client_profile") or "halden")
        rule_id = str(ctx.get("client_rule_id") or "")
        if rule_id:
            client_rules = record.get("client_rules") if isinstance(record.get("client_rules"), list) else []
            rule = next((r for r in client_rules if isinstance(r, dict)
                         and str(r.get("rule_id")) == rule_id), None)
            if not rule:
                return "client rule not found in policy"
            if str(rule.get("currency") or "") != str(ctx.get("currency") or ""):
                return "client rule currency mismatch"
            if money(rule.get("threshold") or "0") > money(ctx.get("amount") or "0"):
                return "client rule threshold no longer permits this amount"
            if str(rule.get("approval_channel") or "") != str(ctx.get("approval_channel") or ""):
                return "client rule channel mismatch"
            expected_idem = stable_key(
                "approval", product_id, row_ticket or ctx_ticket,
                str(ctx.get("line_id") or ""), action, format(ctx_amount, "f"))
            if (str(row.get("idempotency_key") or "")
                    and str(row["idempotency_key"]) != expected_idem):
                return "approval idempotency mismatch"
        if profile != "halden":
            if not ctx.get("minimal"):
                return "generic approval outside the minimal product"
            active = self.store.active_policy(product_id)
            if not active or str(active.get("version") or "") != version:
                return "generic approval policy is not active"
        return ""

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
                if not _approval_amount_matches(
                        data.get("amount"), amount, ctx,
                        str(data.get("currency") or data.get("currency_code") or "")):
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
                settlement_error = self._approval_settlement_error(row, ctx, external_id)
                if settlement_error:
                    product_id = str(row.get("product_id") or "")
                    self.store.audit(
                        "approval_settlement_blocked",
                        {"approval_id": external_id, "local_approval_id": local_id,
                         "reason": settlement_error},
                        product_id=product_id,
                    )
                    world = None
                    try:
                        world = self._world_for_product(product_id)
                        ticket_id = str(row.get("ticket_id") or ctx.get("ticket_id") or "")
                        if ticket_id:
                            reply = ("Thanks for your patience. This request needs a member of our "
                                     "support team; no refund has been issued.")
                            self._note(world, product_id, ticket_id, "approval_unverified",
                                       f"Approval {external_id} not settled: {settlement_error}. "
                                       "No money moved; handed to team.")
                            self._reply(world, product_id, ticket_id, "approval_unverified", reply)
                            self._status(world, product_id, ticket_id, "with_person")
                    except Exception as e:
                        self.store.audit("approval_settlement_reply_failed",
                                         {"approval_id": external_id, "error": str(e)[:300]},
                                         product_id=product_id)
                    finally:
                        if world:
                            try:
                                world.close()
                            except Exception:
                                pass
                    return {"approval_id": external_id, "local_approval_id": local_id,
                            "decision": "approved", "blocked": True, "reason": settlement_error}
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
                version, policy, client_profile, threshold_source, client_rules = active
                world = self._world_for_product(payload["product_id"])
                try:
                    self._handle_ticket(
                        world, product_id=payload["product_id"], version=version, policy=policy,
                        client_profile=client_profile, approval_threshold_source=threshold_source,
                        client_rules=client_rules,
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
