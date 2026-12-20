from __future__ import annotations

import json
from typing import Any

from .orchestrator import _remote_identity, _repo_url, _resolve_product_remote
from .policy import PACKING_CUTOFF_OVERRIDE, SPOILED_ITEM_PHOTO_CARD_REFUND
from .product_gen import generate_product
from .product_provider import provider_for
from .product_repo import ProductRepository, safe_product_name
from .product_runtime import content_digest
from .store import Store
from .util import utc_now_iso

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


def _release_candidate(store: Store, change: dict[str, Any], record: dict[str, Any],
                       rules: list[dict[str, Any]], *, product_root: Any,
                       product_remote: str, provider: Any,
                       excluded_rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Generate, check, commit, publish and verify the product from the approved rules."""
    product_id = str(change.get("product_id") or "")
    order_id = str(change.get("order_id") or "")
    version = str(change.get("target_version") or "")
    if not version:
        raise RuntimeError("change has no target version")
    for rule in rules:
        source = str(rule.get("source") or "") if isinstance(rule, dict) else ""
        if source and not source.startswith(f"change_order:{order_id}"):
            raise RuntimeError("candidate rules belong to a different change order")
    order = store.get_order(order_id) or {}
    client_name = str(order.get("client_name") or "client")
    identity = safe_product_name(client_name)
    remote = _resolve_product_remote(product_remote, identity)
    if remote and _remote_identity(remote) == _remote_identity(_repo_url()):
        raise RuntimeError("product remote must differ from the harness remote")
    repo = ProductRepository(product_root, identity, remote=remote)
    files = generate_product(
        product_id=identity, client_name=client_name, version=version, mold={},
        policy_record=record,
        expected_rule_kinds=[str(r.get("kind")) for r in rules if isinstance(r, dict)],
    )
    repo.ensure()
    repo.write_files(files)
    passed, output = repo.run_checks()
    if not passed:
        raise RuntimeError(f"generated product checks failed: {output}")
    commit = repo.record_version(order_id=order_id, version=version,
                                 title=f"{client_name} {identity}")
    provider = provider or provider_for(repo)
    provider.ensure_repository(repo)
    issue = provider.create_issue(repo, title=f"{client_name} {version}",
                                  body=f"Order: {order_id}\nVersion: {version}\n")
    verified = bool(provider.publish(
        repo, commit, ["desk.py", "checks.py", "policy.json", "README.md"]))
    return {
        "version": version, "product_id": product_id,
        "repo_url": repo.url, "commit_sha": commit,
        "provenance": {
            "product_identity": identity, "repo_url": repo.url, "commit_sha": commit,
            "order_id": order_id, "version": version,
            "issue": issue or f"issues/{safe_product_name(order_id)}-v{version}.md",
            "issue_url": issue or "",
            "checks": "passed", "remote_verified": verified,
            "verified_sha": commit if verified else None,
            "released_at": utc_now_iso(), "activated": True,
            "content_sha256": content_digest(files["desk.py"], files["policy.json"]),
            "approved_rule_ids": [str(r.get("rule_id")) for r in rules if isinstance(r, dict)],
            "approved_rule_kinds": [str(r.get("kind")) for r in rules if isinstance(r, dict)],
            "excluded_rules": list(excluded_rules or []),
        },
    }


def approve_change(store: Store, order_id: str, reviewer: str, reason: str = "", *,
                   product_root: Any = None, product_remote: str = "",
                   provider: Any = None,
                   rule_ids: list[str] | None = None) -> dict[str, Any]:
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
    if product_root is None:
        # Do not activate rules before the matching product version is ready.
        return {"order_id": order_id,
                "error": "product release configuration is required; rules were not activated"}
    if rule_ids is None:
        selected = list(rules)
        excluded: list[dict[str, Any]] = []
    else:
        wanted = [str(r).strip() for r in rule_ids]
        if not wanted or any(not r for r in wanted):
            return {"order_id": order_id, "error": "rule selection must be non-empty ids"}
        if len(wanted) != len(set(wanted)):
            return {"order_id": order_id, "error": "duplicate rule ids were supplied"}
        by_id = {str(r.get("rule_id")): r for r in rules if isinstance(r, dict)}
        unknown = [r for r in wanted if r not in by_id]
        if unknown:
            return {"order_id": order_id,
                    "error": f"unknown rule ids {unknown}; known: {sorted(by_id)}"}
        selected = [by_id[r] for r in wanted]
        selected_ids = set(wanted)
        excluded = [r for r in rules
                    if isinstance(r, dict) and str(r.get("rule_id")) not in selected_ids]
    excluded_details: list[dict[str, Any]] = []
    for rule in excluded:
        if not isinstance(rule, dict):
            continue
        kind = str(rule.get("kind"))
        excluded_details.append({
            "rule_id": str(rule.get("rule_id")),
            "kind": kind,
            "reason": CAPABILITY_WARNINGS.get(kind) or "not selected by the reviewer",
        })
    excluded_kinds = [
        str(r.get("kind")) for r in excluded if isinstance(r, dict)
    ]

    warnings = _warnings(selected)
    if warnings:
        # Capability-dependent rules cannot be activated: the harness cannot
        # execute them, so releasing them would be a false product claim.
        blocked = [w["rule_kind"] for w in warnings]
        detail = "; ".join(w["warning"] for w in warnings)
        store.audit("change_review_blocked",
                    {"rule_kinds": blocked,
                     "capabilities": [w["warning"] for w in warnings],
                     "excluded_rules": excluded_details},
                    order_id=order_id, product_id=product_id)
        return {"order_id": order_id,
                "error": (f"cannot approve: rules {blocked} require unavailable "
                          f"capabilities ({detail})"),
                "blocked_rules": blocked}

    # The product is generated from the policy that will actually be active:
    # the existing base values plus the approved rules (never the candidate's
    # Halden-parsed values).
    merged = _merge_rules(_record(active), selected)
    try:
        release = _release_candidate(store, change, merged, selected,
                                     product_root=product_root,
                                     product_remote=product_remote,
                                     provider=provider,
                                     excluded_rules=excluded_details)
    except Exception as e:
        store.audit("change_review_product_failed",
                    {"error_type": type(e).__name__}, order_id=order_id, product_id=product_id)
        store.update_change_order(order_id, last_error=f"product release failed: {type(e).__name__}")
        return {"order_id": order_id,
                "error": f"product release failed: {type(e).__name__}: {e}"}

    order = store.get_order(order_id) or {}
    note = (f"Reviewed rules released with product commit {release['commit_sha']}; "
            "platform change report not sent.")
    approved_ids = [str(r.get("rule_id")) for r in selected if isinstance(r, dict)]
    approved_kinds = [str(r.get("kind")) for r in selected if isinstance(r, dict)]
    if excluded_details:
        note += " Excluded (not activated, require a new change order): " + ", ".join(
            str(d["kind"]) for d in excluded_details) + "."
    store.activate_reviewed_change(
        order_id=order_id, product_id=product_id, version=target,
        config_json=json.dumps(merged), release=release, reviewer=reviewer,
        run_id=str(order.get("run_id") or "") or None,
        seq=None, note=note,
        approved_rule_ids=approved_ids, approved_rule_kinds=approved_kinds,
        excluded_rules=excluded_details,
    )
    return {"order_id": order_id, "approved": True, "active_version": target,
            "commit_sha": release["commit_sha"], "repo_url": release["repo_url"],
            "rules": approved_kinds, "excluded_rules": excluded_details,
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
                       reason: str = "", product_root: Any = None,
                       product_remote: str = "", provider: Any = None,
                       rule_ids: list[str] | None = None) -> int:
    if action == "list":
        result: Any = {"pending": pending_changes(store)}
    elif not order_id:
        result = {"error": "--order is required"}
    elif action == "show":
        result = inspect_change(store, order_id)
    elif action == "approve":
        result = approve_change(store, order_id, reviewer, reason,
                                product_root=product_root,
                                product_remote=product_remote, provider=provider,
                                rule_ids=rule_ids)
    elif action == "reject":
        result = reject_change(store, order_id, reviewer, reason)
    else:
        result = {"error": f"unknown review action {action}"}
    print(json.dumps(result, indent=2, default=str))
    return 2 if isinstance(result, dict) and result.get("error") else 0
