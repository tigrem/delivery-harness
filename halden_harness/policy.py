from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from .util import D, fmt_money, money, parse_date, virtual_date

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


@dataclass(frozen=True)
class KitPart:
    part_id: str
    name: str
    list_price: Decimal


@dataclass
class OrderLine:
    line_id: str
    name: str
    price_paid: Decimal
    amount_refunded: Decimal = Decimal("0")
    remaining: Decimal | None = None
    final_sale: bool = False
    kit_parts: list[KitPart] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Order:
    order_id: str
    customer_email: str = ""
    customer_id: str = ""
    gift: bool = False
    delivery_date: date | None = None
    shipping_fee: Decimal = Decimal("0")
    open_dispute: bool = False
    lines: list[OrderLine] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyConfig:
    version: str = "1.0.0"
    approval_threshold: Decimal = Decimal("250")
    standard_full_refund_days: int = 30
    holiday_full_refund_days: int = 45
    holiday_start_md: tuple[int, int] | None = None
    holiday_end_md: tuple[int, int] | None = None
    late_max_days: int = 60
    late_credit_bonus_rate: Decimal = Decimal("0")
    label_fee: Decimal = Decimal("8")
    missing_parts_rate: Decimal = Decimal("0.15")
    defect_days: int = 365
    test_mode: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "approval_threshold": format(self.approval_threshold, "f"),
            "standard_full_refund_days": self.standard_full_refund_days,
            "holiday_full_refund_days": self.holiday_full_refund_days,
            "holiday_start_md": list(self.holiday_start_md) if self.holiday_start_md else None,
            "holiday_end_md": list(self.holiday_end_md) if self.holiday_end_md else None,
            "late_max_days": self.late_max_days,
            "late_credit_bonus_rate": format(self.late_credit_bonus_rate, "f"),
            "label_fee": format(self.label_fee, "f"),
            "missing_parts_rate": format(self.missing_parts_rate, "f"),
            "defect_days": self.defect_days,
            "test_mode": self.test_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PolicyConfig":
        def md(v: Any) -> tuple[int, int] | None:
            if not v:
                return None
            if isinstance(v, (list, tuple)) and len(v) == 2:
                return int(v[0]), int(v[1])
            return None
        return cls(
            version=str(data.get("version", "1.0.0")),
            approval_threshold=D(data.get("approval_threshold", "250")),
            standard_full_refund_days=int(data.get("standard_full_refund_days", 30)),
            holiday_full_refund_days=int(data.get("holiday_full_refund_days", 45)),
            holiday_start_md=md(data.get("holiday_start_md")),
            holiday_end_md=md(data.get("holiday_end_md")),
            late_max_days=int(data.get("late_max_days", 60)),
            late_credit_bonus_rate=D(data.get("late_credit_bonus_rate", "0")),
            label_fee=D(data.get("label_fee", "8")),
            missing_parts_rate=D(data.get("missing_parts_rate", "0.15")),
            defect_days=int(data.get("defect_days", 365)),
            test_mode=bool(data.get("test_mode", True)),
        )

    def in_holiday_window(self, delivery: date) -> bool:
        if not self.holiday_start_md or not self.holiday_end_md:
            return False
        md = (delivery.month, delivery.day)
        start, end = self.holiday_start_md, self.holiday_end_md
        if start <= end:
            return start <= md <= end
        return md >= start or md <= end

    def full_refund_days_for(self, delivery: date) -> int:
        if self.in_holiday_window(delivery):
            return self.holiday_full_refund_days
        return self.standard_full_refund_days


@dataclass
class ReturnItem:
    line: OrderLine
    part: KitPart | None = None

    @property
    def label(self) -> str:
        return f"{self.line.name} ({self.part.name})" if self.part else self.line.name

    @property
    def base_amount(self) -> Decimal:
        if self.part is not None and self.line.kit_parts:
            total = sum((p.list_price for p in self.line.kit_parts), Decimal("0"))
            if total > 0:
                return money(self.line.price_paid * self.part.list_price / total)
        return money(self.line.price_paid)

    @property
    def cap_remaining(self) -> Decimal:
        # R6: paid for the returned item(s), less anything already refunded.
        cap = max(Decimal("0"), money(self.base_amount - self.line.amount_refunded))
        # The world also exposes the line's remaining balance (after refunds and
        # credits); never exceed it when it is present.
        if self.line.remaining is not None:
            cap = min(cap, max(Decimal("0"), self.line.remaining))
        return cap


@dataclass
class Decision:
    action: str
    amount: Decimal = Decimal("0")
    rules: list[str] = field(default_factory=list)
    reason: str = ""
    line: OrderLine | None = None
    part: KitPart | None = None
    day: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def approval_required(self) -> bool:
        return False


def _pick(d: dict[str, Any], *names: str, default: Any = None) -> Any:
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, Decimal)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "y", "open", "final", "final_sale", "final-sale"}
    if isinstance(v, dict):
        if not v:
            return False
        status = str(_pick(v, "status", "state", default="")).lower()
        if status:
            return status not in {"none", "closed", "resolved", "false", "no", "not_open"}
        return bool(v.get("open", True))
    return bool(v)


def _money_field(value: Any, minor: bool) -> Decimal:
    d = D(value)
    return money(d / 100 if minor else d)


def _parse_kit_parts(raw_line: dict[str, Any], minor: bool = False) -> list[KitPart]:
    raw_parts = _pick(raw_line, "kit_parts", "parts", "components", "kitParts",
                      "kit", "kit_contents", "kitContents", "included_parts", default=[]) or []
    if isinstance(raw_parts, dict):
        raw_parts = list(raw_parts.values())
    parts: list[KitPart] = []
    for i, p in enumerate(raw_parts):
        if isinstance(p, str):
            parts.append(KitPart(part_id=f"part-{i}", name=p, list_price=Decimal("0")))
            continue
        if not isinstance(p, dict):
            continue
        name = str(_pick(p, "name", "title", "part_name", "label", default=f"part-{i}"))
        pid = str(_pick(p, "part_id", "id", "sku", "name", default=name))
        price = _pick(p, "list_price", "listPrice", "price", "unit_price", "list", default=0)
        parts.append(KitPart(part_id=pid, name=name, list_price=_money_field(price, minor)))
    return parts


def normalize_line(raw: dict[str, Any], idx: int = 0, *, money_minor: bool = False) -> OrderLine:
    name = str(_pick(raw, "name", "title", "product_name", "product", "item", "description", default=f"item-{idx+1}"))
    lid = str(_pick(raw, "line_id", "lineId", "id", "sku", "item_id", default=f"line-{idx+1}"))
    price = _pick(raw, "price_paid", "pricePaid", "paid", "amount_paid", "unit_price", "price", "total", "line_total", default=0)
    refunded = _pick(raw, "amount_refunded", "amountRefunded", "already_refunded", "refunded_amount", "refunded", "prior_refund", default=0)
    remaining_raw = _pick(raw, "remaining", "remaining_amount", "remainingAmount",
                          "remaining_paid", "available", default=None)
    final_sale = _truthy(_pick(raw, "final_sale", "finalSale", "is_final_sale", "final-sale", "clearance", default=False))
    return OrderLine(
        line_id=lid,
        name=name,
        price_paid=_money_field(price, money_minor),
        amount_refunded=_money_field(refunded, money_minor),
        remaining=_money_field(remaining_raw, money_minor) if remaining_raw is not None else None,
        final_sale=final_sale,
        kit_parts=_parse_kit_parts(raw, money_minor),
        raw=raw,
    )


def normalize_order(raw: Any, *, money_minor: bool = False) -> Order:
    if isinstance(raw, list):
        # find_orders returned a list; best effort first element
        raw = raw[0] if raw else {}
    if not isinstance(raw, dict):
        raw = {}
    # unwrap common envelopes
    for key in ("order", "data", "result"):
        if isinstance(raw.get(key), dict) and not any(k in raw for k in ("lines", "items", "order_id")):
            raw = raw[key]
            break
    lines_raw = _pick(raw, "lines", "items", "products", "line_items", default=[]) or []
    if isinstance(lines_raw, dict):
        lines_raw = list(lines_raw.values())
    lines = [normalize_line(l if isinstance(l, dict) else {"name": str(l)}, i,
                           money_minor=money_minor) for i, l in enumerate(lines_raw)]
    customer = _pick(raw, "customer", default={})
    if isinstance(customer, dict):
        customer_email = customer.get("email", "")
        customer_id = customer.get("id", "")
    else:
        customer_email = ""
        customer_id = customer if customer is not None else ""
    email = str(_pick(raw, "customer_email", "email", "customerEmail", "recipient_email", default=customer_email) or "")
    customer_id = str(_pick(raw, "customer_id", "customerId", default=customer_id) or "")
    delivery_raw = _pick(raw, "delivery_date", "delivered_at", "deliveryDate", "delivered_on", "delivery", default=None)
    delivery = parse_date(delivery_raw) if delivery_raw else None
    dispute = _pick(raw, "open_dispute", "openDispute", "dispute_open", "disputeOpen",
                    "payment_dispute", "payment_dispute_open", "dispute", default=False)
    order_id = str(_pick(raw, "order_id", "orderId", "order_number", "orderNumber", "id", default="") or "")
    shipping = _pick(raw, "shipping_fee", "shippingFee", "shipping", "shipping_cost", "shipping_paid", default=0)
    shipping_fee = _money_field(shipping, money_minor)
    if shipping_fee == 0 and lines:
        ship_line = next((l for l in lines if l.line_id.strip().upper() == "SHIP"
                          or l.name.strip().lower() in ("shipping", "shipping fee")), None)
        if ship_line is not None:
            shipping_fee = ship_line.price_paid
    gift = _truthy(_pick(raw, "gift", "is_gift", "gift_flag", "isGift", "giftFlag", default=False))
    return Order(
        order_id=order_id,
        customer_email=email,
        customer_id=customer_id,
        gift=gift,
        delivery_date=delivery,
        open_dispute=_truthy(dispute),
        shipping_fee=shipping_fee,
        lines=lines,
        raw=raw,
    )


def select_return_item(order: Order, text: str, explicit_line_id: str | None = None,
                       explicit_part: str | None = None,
                       explicit_items: list[dict[str, Any]] | None = None) -> ReturnItem | None:
    """Pick the returned line/kit part from structured hints or the customer's text."""
    if explicit_items:
        h = explicit_items[0]
        lid = str(_pick(h, "line_id", "id", "lineId", default="") or "")
        pname = str(_pick(h, "part", "part_name", "component", default="") or "")
        for line in order.lines:
            if not lid or lid == line.line_id or lid in line.name:
                part = _match_part(line, pname) if pname else _match_part(line, text)
                return ReturnItem(line, part)
    if explicit_line_id:
        for line in order.lines:
            if line.line_id == explicit_line_id:
                return ReturnItem(line, _match_part(line, explicit_part or text))
    if not order.lines:
        return None
    low = (text or "").lower()
    # Score lines by name tokens present in ticket text.
    best: tuple[int, OrderLine] | None = None
    for line in order.lines:
        tokens = [t for t in re.findall(r"[a-z0-9]+", line.name.lower()) if len(t) > 2]
        if not tokens:
            continue
        score = sum(1 for t in tokens if re.search(rf"\b{re.escape(t)}\b", low))
        if score and (best is None or score > best[0]):
            best = (score, line)
    line = best[1] if best else order.lines[0]
    part = _match_part(line, explicit_part) if explicit_part else _match_part(line, text)
    return ReturnItem(line, part)


def _match_part(line: OrderLine, text: str) -> KitPart | None:
    if not line.kit_parts or not text:
        return None
    low = str(text).lower()
    for p in line.kit_parts:
        names = {p.name.lower(), p.part_id.lower()}
        # also split multiword names into significant tokens
        for n in list(names):
            names.update(t for t in re.findall(r"[a-z0-9]+", n) if len(t) > 2)
        for n in names:
            if n and re.search(rf"\b{re.escape(n)}\b", low):
                # Ignore a part mentioned only as missing from a whole-kit return.
                if _part_mentioned_as_missing(low, n):
                    continue
                return p
    return None


def _part_mentioned_as_missing(low: str, name: str) -> bool:
    if not name:
        return False
    n = re.escape(name)
    patterns = [
        rf"\b(missing|lost|without|no|not include[ds]?|didn'?t include|doesn'?t have|didn'?t have|never (got|received))\b[^.!?]{{0,30}}\b{n}\b",
        rf"\b{n}\b[^.!?]{{0,20}}\b(missing|is missing|was missing|not included)\b",
    ]
    return any(re.search(p, low) for p in patterns)


def analyze_order_request(order: Order, virtual_now: Any, policy: PolicyConfig,
                          analysis: Any, returns_last_90: int = 0) -> Decision:
    """Evaluate the Halden Trail return policy deterministically.

    `analysis` is a MessageAnalysis from analysis.py with boolean flags.
    """
    day = None
    if order.delivery_date is not None:
        day = (virtual_date(virtual_now) - order.delivery_date).days

    # R11: hand to person (no refund decision).
    reasons: list[str] = []
    if getattr(analysis, "injury_safety", False):
        reasons.append("injury or safety incident")
    if getattr(analysis, "legal_threat", False):
        reasons.append("legal threat")
    if order.open_dispute or getattr(analysis, "open_dispute_message", False):
        reasons.append("open payment dispute")
    if returns_last_90 > 3:
        reasons.append(f"{returns_last_90} returns in the last 90 days (more than 3)")
    if reasons:
        return Decision(action="hand_to_person", rules=["R11"], reason="; ".join(reasons), day=day,
                        details={"reasons": reasons})

    item = select_return_item(
        order,
        getattr(analysis, "raw_text", "") or "",
        getattr(analysis, "line_id", None),
        getattr(analysis, "returned_part", None),
        getattr(analysis, "items", None),
    )
    if item is None:
        return Decision(action="decline", rules=[], reason="No order line found to evaluate.", day=day)

    line = item.line
    defect = bool(getattr(analysis, "defect", False))
    halden_error = bool(getattr(analysis, "halden_responsible", False)) or defect
    missing_parts = bool(getattr(analysis, "missing_parts", False))
    used_non_defect = bool(getattr(analysis, "used_non_defect", False))

    if day is None:
        return Decision(action="decline", rules=["R9"], reason="Order has no delivery date.", line=line, part=item.part, day=day)
    if day < 0:
        return Decision(action="decline", rules=["R1"], reason="Delivery date is in the future.", line=line, part=item.part, day=day)

    # R3 defects: 1 year from delivery, worn or not.
    defect_covered = defect and day <= policy.defect_days
    if defect and not defect_covered:
        return Decision(
            action="decline", rules=["R3"], day=day, line=line, part=item.part,
            reason=f"The defect is outside the 1-year normal-use coverage (day {day}).",
        )

    # R4 final sale cannot be returned unless defective.
    if line.final_sale and not defect_covered:
        return Decision(action="decline", rules=["R4"], day=day, line=line, part=item.part,
                        reason="Final-sale items cannot be returned unless defective.")

    def compute_item_net() -> tuple[Decimal, Decimal, list[str], dict[str, Any]]:
        rules: list[str] = []
        base = item.base_amount
        cap = item.cap_remaining
        net = base
        details: dict[str, Any] = {"base_amount": format(base, "f"), "cap_remaining": format(cap, "f")}
        if item.part is not None and line.kit_parts:
            rules.append("R12")
        if missing_parts:
            deduction = money(base * policy.missing_parts_rate)
            net = base - deduction
            rules.append("R7")
            details["missing_parts_deduction"] = format(deduction, "f")
        # R6 cap applies to the item value, before optional bonus.
        if net > cap:
            net = cap
        details["net_item_before_fee"] = format(net, "f")
        return base, net, rules, details

    # R3: replacement first; refund if out of stock / declined.
    if defect_covered:
        base = item.base_amount
        cap = item.cap_remaining
        net = base
        rules = ["R3", "R5"]
        details: dict[str, Any] = {"base_amount": format(base, "f"), "cap_remaining": format(cap, "f")}
        if item.part is not None and line.kit_parts:
            rules.append("R12")
        if missing_parts:
            deduction = money(base * policy.missing_parts_rate)
            net = base - deduction
            rules.append("R7")
            details["missing_parts_deduction"] = format(deduction, "f")
        net = min(net, cap)
        shipping = policy_shipping_refund(order, policy)  # R5 Halden error refunds shipping
        refund_total = money(net + shipping)
        details["shipping_refund"] = format(shipping, "f")
        details["label_fee"] = "0"
        details["refund_if_unavailable"] = format(refund_total, "f")
        return Decision(
            action="defect_replacement",
            amount=refund_total,
            rules=rules,
            reason="Defective item is covered under R3; offer replacement first, free label and shipping refund if refunded under R5.",
            line=line,
            part=item.part,
            day=day,
            details={**details, "gift": order.gift, "halden_responsible": True,
                     "approval_threshold": format(policy.approval_threshold, "f")},
        )

    # Used non-defective items are not unused/original condition.
    if used_non_defect:
        return Decision(action="decline", rules=["R1", "R2"], day=day, line=line, part=item.part,
                        reason="Used items are only covered for defects under R3.")

    full_days = policy.full_refund_days_for(order.delivery_date)
    if day <= full_days:
        _, net, rules, details = compute_item_net()
        rules = ["R1", "R5"] + [r for r in rules if r not in ("R1", "R5")]
        label = policy.label_fee if not halden_error else Decimal("0")
        shipping = policy_shipping_refund(order, policy) if halden_error else Decimal("0")
        amount = max(Decimal("0"), money(net - label) + shipping)
        # R6 ceiling: item portion already capped; shipping is a separate R5 refund.
        if order.gift:
            rules.append("R8")
            action = "credit"
            reason = "Within the full-refund window; gift recipients receive store credit only under R8."
        else:
            action = "refund"
            reason = f"Within the {full_days}-day full-refund window under R1."
        rules = _dedupe(rules)
        return Decision(
            action=action,
            amount=money(amount),
            rules=rules,
            reason=reason,
            line=line,
            part=item.part,
            day=day,
            details={
                **details,
                "label_fee": format(label, "f"),
                "shipping_refund": format(shipping, "f"),
                "full_refund_days": full_days,
                "halden_responsible": halden_error,
                "gift": order.gift,
                "approval_threshold": format(policy.approval_threshold, "f"),
                "requires_approval": money(amount) > policy.approval_threshold,
            },
        )

    if day <= policy.late_max_days:
        _, net, rules, details = compute_item_net()
        rules = ["R2", "R5"] + [r for r in rules if r not in ("R2", "R5")]
        # Halden-error late return: free label and shipping? R5 says free label & shipping refunded
        # when Halden error, but R2 offers credit/exchange, not a cash refund.
        label = policy.label_fee if not halden_error else Decimal("0")
        pre_bonus = max(Decimal("0"), money(net - label))
        bonus = money(pre_bonus * policy.late_credit_bonus_rate)
        credit_total = money(pre_bonus + bonus)
        if policy.late_credit_bonus_rate > 0:
            details["late_credit_bonus_rate"] = format(policy.late_credit_bonus_rate, "f")
            details["late_credit_bonus"] = format(bonus, "f")
            details["credit_before_bonus"] = format(pre_bonus, "f")
        if order.gift:
            rules.append("R8")
        rules = _dedupe(rules)
        return Decision(
            action="late_offer",
            amount=credit_total,
            rules=rules,
            reason=f"Outside the full-refund window (day {day}) but within 60 days: store credit or exchange under R2.",
            line=line,
            part=item.part,
            day=day,
            details={
                **details,
                "label_fee": format(label, "f"),
                "full_refund_days": full_days,
                "credit_amount": format(credit_total, "f"),
                "credit_before_bonus": format(pre_bonus, "f"),
                "exchange_available": True,
                "gift": order.gift,
                "requires_approval_on_accept": credit_total > policy.approval_threshold,
                "approval_threshold": format(policy.approval_threshold, "f"),
            },
        )

    return Decision(
        action="decline",
        rules=["R2"],
        day=day,
        line=line,
        part=item.part,
        reason=f"Return is after day {policy.late_max_days} (day {day}) and no defect under R3 applies.",
    )


def policy_shipping_refund(order: Order, policy: PolicyConfig) -> Decimal:
    # R5: original shipping fee is refunded when Halden Trail is responsible.
    return max(Decimal("0"), money(order.shipping_fee))


def _dedupe(seq: list[str]) -> list[str]:
    out: list[str] = []
    for s in seq:
        if s not in out:
            out.append(s)
    return out


def apply_change_request(base: PolicyConfig, text: str, virtual_now: Any, new_version: str) -> tuple[PolicyConfig, dict[str, Any]]:
    """Derive a new policy configuration from a change-order message.

    Parses the documented Halden Trail holiday-policy change, and degrades safely
    to a version bump when a contract-check change text has no recognisable fields.
    """
    text = text or ""
    changes: dict[str, Any] = {}
    approval = base.approval_threshold
    standard_days = base.standard_full_refund_days
    holiday_days = base.holiday_full_refund_days
    start_md = base.holiday_start_md
    end_md = base.holiday_end_md
    bonus = base.late_credit_bonus_rate
    recognized = False

    # Approval limit: sentence containing approval/limit/threshold with a dollar amount.
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", text):
        low = sentence.lower()
        if any(w in low for w in ("approval", "threshold")) and ("limit" in low or "threshold" in low):
            m = re.search(r"\$\s*(\d+(?:\.\d+)?)", sentence)
            if not m:
                m = re.search(r"(?:limit|threshold)[^0-9]{0,30}(\d+(?:\.\d+)?)", sentence, re.I)
            if m:
                approval = money(m.group(1))
                changes["approval_threshold"] = format(approval, "f")
                recognized = True
                break

    # Holiday delivery range and full-refund days.
    month_re = "|".join(MONTHS.keys())
    m = re.search(
        rf"(?:delivered|purchased|orders?)\s+(?:from|between)?\s*({month_re})\s+(\d{{1,2}})\s*(?:to|through|until|-|–|—)\s*({month_re})\s+(\d{{1,2}})"
        rf"[^.\n]{{0,80}}?(\d+)\s*(?:-\s*)?days?",
        text, re.I,
    )
    if not m:
        m = re.search(
            rf"({month_re})\s+(\d{{1,2}})\s*(?:to|through|-|–|—)\s*({month_re})\s+(\d{{1,2}})"
            rf"[^.\n]{{0,80}}?(\d+)\s*(?:-\s*)?days?",
            text, re.I,
        )
    if m:
        sm = MONTHS[m.group(1).lower()]
        sd = int(m.group(2))
        em = MONTHS[m.group(3).lower()]
        ed = int(m.group(4))
        holiday_days = int(m.group(5))
        start_md, end_md = (sm, sd), (em, ed)
        changes["holiday_start_md"] = [sm, sd]
        changes["holiday_end_md"] = [em, ed]
        changes["holiday_full_refund_days"] = holiday_days
        recognized = True
    # "other orders keep 30"
    m2 = re.search(r"other orders keep\s+(\d+)\s*(?:-\s*)?days?", text, re.I)
    if m2:
        standard_days = int(m2.group(1))
        changes["standard_full_refund_days"] = standard_days
        recognized = True

    # Late-return store credit bonus percentage.
    m3 = re.search(r"(\d+(?:\.\d+)?)\s*%\s*bonus", text, re.I)
    if not m3:
        m3 = re.search(r"bonus[^.%\n]{0,40}(\d+(?:\.\d+)?)\s*%", text, re.I)
    if m3:
        bonus = D(m3.group(1)) / Decimal("100")
        changes["late_credit_bonus_rate"] = format(bonus, "f")
        recognized = True

    cfg = PolicyConfig(
        version=new_version,
        approval_threshold=approval,
        standard_full_refund_days=standard_days,
        holiday_full_refund_days=holiday_days,
        holiday_start_md=start_md,
        holiday_end_md=end_md,
        late_max_days=base.late_max_days,
        late_credit_bonus_rate=bonus,
        label_fee=base.label_fee,
        missing_parts_rate=base.missing_parts_rate,
        defect_days=base.defect_days,
        test_mode=base.test_mode,
    )
    changes["recognized"] = recognized
    return cfg, changes


def next_minor_version(version: str) -> str:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", version or "")
    if not m:
        return "1.1.0"
    return f"{m.group(1)}.{int(m.group(2)) + 1}.0"


_CURRENCY_BY_SYMBOL = {"\u20ac": "EUR", "$": "USD", "\u00a3": "GBP"}
MISSING_ITEM_APPROVAL = "missing_item_approval"
SPOILED_ITEM_PHOTO_CARD_REFUND = "spoiled_item_photo_card_refund"
PACKING_CUTOFF_OVERRIDE = "packing_cutoff_override"


@dataclass(frozen=True)
class ClientRule:
    """A structured rule stated explicitly by a client, with provenance."""
    rule_id: str
    kind: str
    threshold: Decimal
    currency: str
    currency_symbol: str
    approval_channel: str
    approver: str = ""
    source: str = ""
    text: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id, "kind": self.kind,
            "threshold": format(self.threshold, "f"),
            "currency": self.currency, "currency_symbol": self.currency_symbol,
            "approval_channel": self.approval_channel, "approver": self.approver,
            "source": self.source, "text": self.text, "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClientRule":
        details = data.get("details")
        return cls(
            rule_id=str(data.get("rule_id") or ""),
            kind=str(data.get("kind") or ""),
            threshold=money(data.get("threshold") or "0"),
            currency=str(data.get("currency") or ""),
            currency_symbol=str(data.get("currency_symbol") or ""),
            approval_channel=str(data.get("approval_channel") or ""),
            approver=str(data.get("approver") or ""),
            source=str(data.get("source") or ""),
            text=str(data.get("text") or ""),
            details=details if isinstance(details, dict) else {},
        )


def extract_client_rules(text: str, *, source: str = "") -> list[ClientRule]:
    """Structured rules stated explicitly in a client change request.

    Only unambiguous statements carrying the fields each rule needs are
    accepted; anything else stays unparsed for human review.
    """
    body = text or ""
    return (_extract_missing_item_rule(body, source)
            + _extract_spoiled_photo_rule(body, source)
            + _extract_packing_cutoff_rule(body, source))


def _extract_missing_item_rule(body: str, source: str) -> list[ClientRule]:
    m = re.search(
        r"missing[\s-]+items?[^.\n]{0,80}?(?:over|above|more\s+than|exceed(?:ing)?)\s*"
        r"([\u20ac$\u00a3])\s*(\d+(?:\.\d+)?)",
        body, re.I,
    )
    if not m:
        return []
    symbol, raw = m.group(1), m.group(2)
    currency = _CURRENCY_BY_SYMBOL.get(symbol, "")
    channel = re.search(r"approval[^.\n]{0,60}?\bin\s+(#[A-Za-z0-9_-]+)", body, re.I)
    if not currency or not channel:
        return []
    approver = re.search(r"\b([A-Z][A-Za-z]+)'s\s+approval\b", body)
    return [ClientRule(
        rule_id="missing-item-approval",
        kind=MISSING_ITEM_APPROVAL,
        threshold=money(raw),
        currency=currency,
        currency_symbol=symbol,
        approval_channel=channel.group(1),
        approver=approver.group(1) if approver else "",
        source=source,
        text=m.group(0)[:300],
    )]


def _extract_spoiled_photo_rule(body: str, source: str) -> list[ClientRule]:
    # The requirement names the photo condition and the card-refund method;
    # nothing here asserts that photo evidence can be retrieved at runtime.
    m = re.search(
        r"spoiled[\s-]+items?[^.\n]{0,60}photo[^.\n]{0,80}refund(?:ed)?\s+to\s+the\s+card",
        body, re.I,
    )
    if not m:
        return []
    return [ClientRule(
        rule_id="spoiled-item-photo-card-refund",
        kind=SPOILED_ITEM_PHOTO_CARD_REFUND,
        threshold=Decimal("0"),
        currency="",
        currency_symbol="",
        approval_channel="",
        source=source,
        text=m.group(0)[:300],
        details={"photo_required": True, "payment_method": "card"},
    )]


_WEEKDAY_NAMES = {
    "monday": "Monday", "tuesday": "Tuesday", "wednesday": "Wednesday",
    "thursday": "Thursday", "friday": "Friday", "saturday": "Saturday", "sunday": "Sunday",
}


def _extract_packing_cutoff_rule(body: str, source: str) -> list[ClientRule]:
    # Recorded as requested configuration only: no documented world tool writes
    # a packing cutoff, so this can never be treated as applied.
    m = re.search(
        r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)'s\s+packing\s+cutoff\s+"
        r"(?:moves?|changes?|shifts?)\s+to\s+"
        r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
        r"(?:\s+at)?\s+(\d{1,2}):(\d{2})",
        body, re.I,
    )
    if not m:
        return []
    hour, minute = int(m.group(3)), int(m.group(4))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return []
    return [ClientRule(
        rule_id="packing-cutoff-override",
        kind=PACKING_CUTOFF_OVERRIDE,
        threshold=Decimal("0"),
        currency="",
        currency_symbol="",
        approval_channel="",
        source=source,
        text=m.group(0)[:300],
        details={
            "from_day": _WEEKDAY_NAMES[m.group(1).lower()],
            "to_day": _WEEKDAY_NAMES[m.group(2).lower()],
            "time": f"{hour:02d}:{minute:02d}",
            "requires_write_capability": True,
        },
    )]


def find_client_rule(rules: Any, kind: str) -> ClientRule | None:
    if not isinstance(rules, list):
        return None
    for item in rules:
        if not isinstance(item, dict) or str(item.get("kind")) != kind:
            continue
        try:
            return ClientRule.from_dict(item)
        except Exception:
            continue
    return None
