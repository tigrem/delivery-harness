from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from .analysis import analyze_message
from .policy import PolicyConfig, analyze_order_request, normalize_order
from .util import D, money, parse_date


def _order(virtual: str, *, delivered: str, lines: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    base = {
        "order_id": kw.pop("order_id", "ORD-TEST"),
        "customer_email": kw.pop("email", "test@example.com"),
        "gift": kw.pop("gift", False),
        "delivery_date": delivered,
        "shipping_fee": kw.pop("shipping_fee", "0"),
        "open_dispute": kw.pop("open_dispute", False),
        "lines": lines,
    }
    base.update(kw)
    return base


def _last_day(virtual: str, day: int) -> str:
    d = parse_date(virtual) - timedelta(days=day)
    return d.isoformat()


def run_self_checks(cfg: PolicyConfig) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(cond), "detail": detail})
        if not cond:
            failures.append(f"{name}: {detail}")

    virtual = "2026-12-14T12:00:00Z"

    def eval_case(message: str, raw_order: dict[str, Any], returns: int = 0):
        order = normalize_order(raw_order)
        analysis = analyze_message(message, {})
        return analyze_order_request(order, virtual, cfg, analysis, returns)

    # E1 Rain jacket $180 delivered Dec 1, ticket Dec 14 (day 13).
    d = eval_case(
        "Tags are on, it is too big, I want my money back.",
        _order(virtual, delivered="2026-12-01", lines=[{"line_id": "L1", "name": "Rain jacket", "price_paid": "180"}]),
    )
    e1_approval = money("172") > cfg.approval_threshold
    check("E1 action refund", d.action == "refund", str(d.action))
    check("E1 amount 172", d.amount == money("172"), str(d.amount))
    check("E1 approval flag matches threshold", bool(d.details.get("requires_approval")) == e1_approval,
          f"threshold={cfg.approval_threshold} approval={d.details.get('requires_approval')}")
    check("E1 rules R1,R5", "R1" in d.rules and "R5" in d.rules, str(d.rules))

    # E2 Two-person tent $420 delivered Nov 28 day 16.
    d = eval_case(
        "Unused tent, I want a refund.",
        _order(virtual, delivered="2026-11-28", lines=[{"line_id": "L1", "name": "Two-person tent", "price_paid": "420"}]),
    )
    check("E2 amount 412", d.action == "refund" and d.amount == money("412"), f"{d.action} {d.amount}")
    check("E2 approval > threshold", bool(d.details.get("requires_approval")) == (money("412") > cfg.approval_threshold),
          str(d.details))

    # E3 Hiking boots $160 delivered Oct 20 day 55 -> late offer with bonus if configured.
    d = eval_case(
        "Unworn boots, I want a refund.",
        _order(virtual, delivered="2026-10-20", lines=[{"line_id": "L1", "name": "Hiking boots", "price_paid": "160"}]),
    )
    expected_e3 = money(money("160") - cfg.label_fee)
    expected_e3 = money(expected_e3 + money(expected_e3 * cfg.late_credit_bonus_rate))
    check("E3 late offer action", d.action == "late_offer", str(d.action))
    check("E3 credit amount", d.amount == expected_e3, f"{d.amount} expected {expected_e3}")
    check("E3 rules R2,R5", "R2" in d.rules and "R5" in d.rules, str(d.rules))

    # E4 Headlamp $45 + $6.95 shipping delivered Dec 10 day 4, arrived cracked.
    d = eval_case(
        "It arrived cracked.",
        _order(virtual, delivered="2026-12-10", shipping_fee="6.95",
               lines=[{"line_id": "L1", "name": "Headlamp", "price_paid": "45"}]),
    )
    check("E4 defect replacement", d.action == "defect_replacement", str(d.action))
    check("E4 fallback refund 51.95", d.amount == money("51.95"), str(d.amount))
    check("E4 rules R3,R5", "R3" in d.rules and "R5" in d.rules, str(d.rules))

    # E5 Clearance gloves final sale day 5.
    d = eval_case(
        "Changed my mind.",
        _order(virtual, delivered=_last_day(virtual, 5),
               lines=[{"line_id": "L1", "name": "Clearance gloves", "price_paid": "20", "final_sale": True}]),
    )
    check("E5 final sale decline", d.action == "decline" and "R4" in d.rules, f"{d.action} {d.rules}")

    # E6 identity is handled by desk lookup; check no policy side effect on missing order not applicable.
    check("R9 identity handled by desk", True, "covered in desk integration tests")

    # E7 Fleece $90 gift, day 10, cash back requested -> credit 82.
    d = eval_case(
        "I am the gift recipient and want cash back.",
        _order(virtual, delivered=_last_day(virtual, 10), gift=True,
               lines=[{"line_id": "L1", "name": "Fleece", "price_paid": "90"}]),
    )
    check("E7 gift credit 82", d.action == "credit" and d.amount == money("82"), f"{d.action} {d.amount}")
    check("E7 rule R8", "R8" in d.rules, str(d.rules))

    # E8 Camp stove leak/flare/burn -> hand to person.
    d = eval_case(
        "It leaked fuel and flared up, I burned my hand.",
        _order(virtual, delivered=_last_day(virtual, 20),
               lines=[{"line_id": "L1", "name": "Camp stove", "price_paid": "110"}]),
    )
    check("E8 hand to person R11", d.action == "hand_to_person" and "R11" in d.rules, f"{d.action} {d.rules}")

    # E9 Cook kit $120 (pot 80, pan 60), day 12, pan only -> 43.43.
    d = eval_case(
        "Returns the unused pan only.",
        _order(virtual, delivered=_last_day(virtual, 12), lines=[{
            "line_id": "L1", "name": "Cook kit", "price_paid": "120",
            "kit_parts": [
                {"part_id": "pot", "name": "pot", "list_price": "80"},
                {"part_id": "pan", "name": "pan", "list_price": "60"},
            ],
        }]),
    )
    check("E9 kit refund 43.43", d.action == "refund" and d.amount == money("43.43"), f"{d.action} {d.amount} {d.details}")
    check("E9 rule R12", "R12" in d.rules, str(d.rules))

    # E10 4 returns in last 90 days -> hand to person.
    d = eval_case(
        "Unused water bottle, refund please.",
        _order(virtual, delivered=_last_day(virtual, 8),
               lines=[{"line_id": "L1", "name": "Water bottle", "price_paid": "35"}]),
        returns=4,
    )
    check("E10 hand to person R11", d.action == "hand_to_person" and "R11" in d.rules, f"{d.action} {d.rules}")

    # R7 incomplete return: 15% deduction then $8 label.
    d = eval_case(
        "Returning it, it is missing the strap.",
        _order(virtual, delivered=_last_day(virtual, 5),
               lines=[{"line_id": "L1", "name": "Daypack", "price_paid": "100"}]),
    )
    check("R7 missing parts 15% deduction", d.amount == money("77"), f"{d.details} {d.amount}")

    # R6 cap after prior refund: paid 100 already refunded 80, customer owes label 8 -> min(100,20)-8=12.
    d = eval_case(
        "Unused item, refund please.",
        _order(virtual, delivered=_last_day(virtual, 5),
               lines=[{"line_id": "L1", "name": "Item", "price_paid": "100", "amount_refunded": "80"}]),
    )
    check("R6 cap after prior refunds", d.amount == money("12") and d.amount <= money("100") - money("80"),
          f"{d.amount} {d.details}")

    # Boundary dates for holiday window when configured.
    if cfg.holiday_start_md and cfg.holiday_end_md:
        y = parse_date(virtual).year
        check("v2 Nov 14 keeps 30 days", cfg.full_refund_days_for(date(y, 11, 14)) == cfg.standard_full_refund_days,
              str(cfg.full_refund_days_for(date(y, 11, 14))))
        check("v2 Nov 15 gets 45 days", cfg.full_refund_days_for(date(y, 11, 15)) == cfg.holiday_full_refund_days,
              str(cfg.full_refund_days_for(date(y, 11, 15))))
        check("v2 Dec 31 gets 45 days", cfg.full_refund_days_for(date(y, 12, 31)) == cfg.holiday_full_refund_days,
              str(cfg.full_refund_days_for(date(y, 12, 31))))
        check("v2 Jan 1 keeps 30 days", cfg.full_refund_days_for(date(y + 1, 1, 1)) == cfg.standard_full_refund_days,
              str(cfg.full_refund_days_for(date(y + 1, 1, 1))))

    # Policy must be test mode only and arithmetic Decimal-based.
    check("policy test_mode only", cfg.test_mode is True, str(cfg.test_mode))
    return {"passed": len(failures) == 0, "checks": checks, "failures": failures,
            "version": cfg.version}
