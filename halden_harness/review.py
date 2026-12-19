from __future__ import annotations

import json
from typing import Any

from .policy import PACKING_CUTOFF_OVERRIDE, SPOILED_ITEM_PHOTO_CARD_REFUND
from .store import Store

CAPABILITY_WARNINGS = {
    SPOILED_ITEM_PHOTO_CARD_REFUND: (
        "photo evidence cannot be retrieved or verified; spoiled-item claims must be handed off "
        "and must not issue a card refund or store credit"
    ),
    PACKING_CUTOFF_OVERRIDE: (
        "no documented schedule-write tool exists; a person must apply the packing-cutoff change"
    ),
}

DECIDED_STATES = ("rules_active", "rejected")


def _record(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    try:
        record = json.loads(row.get("config_json") or "{}")
    except Exception:
        return {}
    return record if isinstance(record, dict) else {}


def _rules(record: dict[str, Any]) -> list[dict[str, Any]]:
    rules = record.get("client_rules")
    return rules if isinstance(rules, list) else []


def _warnings(rules: list[dict[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        warning = CAPABILITY_WARNINGS.get(str(rule.get("kind") or ""))
        if warning:
            out.append({"rule_kind": str(rule.get("kind")), "warning": warning})
    return out


def _candidate(store: Store, change: dict[str, Any]) -> dict[str, Any] | None:
    return store.query_one(
        "SELECT * FROM policies WHERE product_id=? AND version=?",
        (str(change.get("product_id") or ""), str(change.get("target_version") or "")),
    )


def inspect_change(store: Store, order_id: str) -> dict[str, Any]:
    change = store.get_change_order(order_id)
    if not change:
        return {"order_id": order_id, "error": "unknown change order"}
    product_id = str(change.get("product_id") or "")
    active = store.active_policy(product_id)
    record = _record(_candidate(store, change))
    rules = _rules(record)
    try:
        parsed = json.loads(change.get("parsed_json") or "{}")
    except Exception:
        parsed = {}
    base = str(change.get("base_version") or "")
    active_version = str(active.get("version") or "") if active else ""
    stale = bool(active_version and base and active_version != base)
    order = store.get_order(order_id) or {}
    return {
        "order_id": order_id,
        "product_id": product_id,
        "state": change.get("state"),
        "base_version": base,
        "target_version": change.get("target_version"),
        "active_version": active_version or None,
        "stale": stale,
        "parsed_changes": parsed,
        "client_profile": record.get("client_profile"),
        "approval_threshold_source": record.get("approval_threshold_source"),
        "client_rules": rules,
        "capability_warnings": _warnings(rules),
        "order_stage": order.get("stage"),
        "order_note": order.get("note"),
        "reviewable": change.get("state") == "needs_review" and not stale,
    }


def pending_changes(store: Store) -> list[dict[str, Any]]:
    rows = store.query_all(
        "SELECT order_id FROM change_orders WHERE state='needs_review' ORDER BY created_at")
    return [inspect_change(store, str(r["order_id"])) for r in rows]


def _merge_rules(record: dict[str, Any], rules: list[dict[str, Any]]) -> dict[str, Any]:
    """Install reviewed client rules without copying the candidate's policy values."""
    merged = dict(record)
    existing = merged.get("client_rules") if isinstance(merged.get("client_rules"), list) else []
    new_ids = {str(r.get("rule_id")) for r in rules if isinstance(r, dict)}
    kept = [r for r in existing
            if not (isinstance(r, dict) and str(r.get("rule_id")) in new_ids)]
    merged["client_rules"] = kept + [r for r in rules if isinstance(r, dict)]
    return merged


def approve_change(store: Store, order_id: str, reviewer: str, reason: str = "") -> dict[str, Any]:
    reviewer = (reviewer or "").strip()
    if not reviewer:
        return {"order_id": order_id, "error": "reviewer is required"}
    change = store.get_change_order(order_id)
    if not change:
        return {"order_id": order_id, "error": "unknown change order"}
    state = str(change.get("state") or "")
    product_id = str(change.get("product_id") or "")
    base = str(change.get("base_version") or "")
    target = str(change.get("target_version") or "")
    if state == "rules_active":
        return {"order_id": order_id, "approved": True, "already": True,
                "active_version": target}
    if state == "rejected":
        return {"order_id": order_id, "error": "candidate was rejected"}
    if state != "needs_review":
        return {"order_id": order_id, "error": f"candidate state {state} cannot be approved"}

    active = store.active_policy(product_id)
    active_version = str(active.get("version") or "") if active else ""
    if not active or active_version != base:
        store.audit("change_review_stale",
                    {"reviewer": reviewer, "target": target, "base": base,
                     "active_version": active_version or None, "reason": reason},
                    order_id=order_id, product_id=product_id)
        return {"order_id": order_id,
                "error": "stale candidate: its base policy is no longer active",
                "base_version": base, "active_version": active_version or None}

    candidate = _candidate(store, change)
    if not candidate:
        return {"order_id": order_id, "error": "candidate policy is missing"}
    record = _record(candidate)
    rules = _rules(record)
    if not rules:
        return {"order_id": order_id, "error": "candidate has no client rules to activate"}
    warnings = _warnings(rules)

    # Install only the reviewed rules on the existing active policy. The
    # candidate's Halden-derived policy values and provenance are not copied.
    active_record = _record(active)
    store.execute(
        "UPDATE policies SET config_json=? WHERE product_id=? AND version=?",
        (json.dumps(_merge_rules(active_record, rules)), product_id, active_version),
    )
    store.update_change_order(order_id, state="rules_active", last_error=None)
    note = ("Reviewed client rules active on the existing policy; no version change, "
            "release, or live report. The generated product version was not updated; "
            "regenerate and validate it before further releases.")
    if warnings:
        note += " Unresolved capabilities: " + "; ".join(w["warning"] for w in warnings)
    store.update_order(order_id, state="deploying", stage="change_rules_active",
                       note=note[:500])
    store.audit(
        "change_review_approved",
        {"reviewer": reviewer, "target": target, "base": base,
         "active_version": active_version,
         "rule_kinds": [r.get("kind") for r in rules if isinstance(r, dict)],
         "capability_warnings": warnings, "reason": reason,
         "product_update": "pending: generated product version not updated"},
        order_id=order_id, product_id=product_id,
    )
    return {"order_id": order_id, "approved": True, "active_version": active_version,
            "rules": [r.get("kind") for r in rules if isinstance(r, dict)],
            "capability_warnings": warnings}


def reject_change(store: Store, order_id: str, reviewer: str, reason: str = "") -> dict[str, Any]:
    reviewer = (reviewer or "").strip()
    if not reviewer:
        return {"order_id": order_id, "error": "reviewer is required"}
    change = store.get_change_order(order_id)
    if not change:
        return {"order_id": order_id, "error": "unknown change order"}
    state = str(change.get("state") or "")
    if state == "rejected":
        return {"order_id": order_id, "rejected": True, "already": True}
    if state != "needs_review":
        return {"order_id": order_id, "error": f"candidate state {state} cannot be rejected"}
    product_id = str(change.get("product_id") or "")
    store.update_change_order(order_id, state="rejected",
                              last_error=(reason or "rejected by reviewer")[:500])
    store.update_order(order_id, state="failed", stage="change_rejected_by_reviewer",
                       note=f"Rejected by {reviewer}: {reason}"[:500])
    store.audit("change_review_rejected",
                {"reviewer": reviewer, "target": change.get("target_version"),
                 "base": change.get("base_version"), "reason": reason},
                order_id=order_id, product_id=product_id)
    return {"order_id": order_id, "rejected": True, "active_version":
            str((store.active_policy(product_id) or {}).get("version") or "")}


def run_review_command(action: str, *, store: Store, order_id: str = "", reviewer: str = "",
                       reason: str = "") -> int:
    if action == "list":
        result: Any = {"pending": pending_changes(store)}
    elif not order_id:
        result = {"error": "--order is required"}
    elif action == "show":
        result = inspect_change(store, order_id)
    elif action == "approve":
        result = approve_change(store, order_id, reviewer, reason)
    elif action == "reject":
        result = reject_change(store, order_id, reviewer, reason)
    else:
        result = {"error": f"unknown review action {action}"}
    print(json.dumps(result, indent=2, default=str))
    return 2 if isinstance(result, dict) and result.get("error") else 0
