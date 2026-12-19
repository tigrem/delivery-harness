"""Verified loading of a pinned product release.

Trust boundary: only a commit recorded in release provenance, from a repository
under the operator-configured product root, whose artifact digest matches the
recorded provenance, is loaded. The loaded module is ordinary Python running in
this process - there is no sandbox - so the digest and repository controls are
the only integrity guarantees. This module never performs financial actions.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .product_repo import ProductRepository

CONTRACT_VERSION = "1"
DECISION_CONTRACT_VERSION = "1"
ENTRY_FUNCTIONS = ("missing_item_decision", "spoiled_item_payment_method", "decide")
_DECISION_FIELDS = {"contract_version", "rule_id", "approval_required",
                    "approval_channel", "reason", "error"}
_CHANNEL_RE = re.compile(r"#?[A-Za-z0-9][A-Za-z0-9_-]{0,199}")
_CACHE: dict[tuple[str, str, str], "PinnedProduct"] = {}
_CACHE_LOCK = threading.Lock()


class ProductRuntimeError(RuntimeError):
    pass


def content_digest(desk_source: str, policy_source: str) -> str:
    h = hashlib.sha256()
    h.update((desk_source or "").encode("utf-8"))
    h.update(b"\0")
    h.update((policy_source or "").encode("utf-8"))
    return h.hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


@dataclass(frozen=True)
class PinnedProduct:
    identity: str
    version: str
    commit: str
    repo_url: str
    digest: str
    module: Any


@dataclass(frozen=True)
class ProductDecision:
    rule_id: str
    approval_required: bool | None
    approval_channel: str | None
    reason: str


@dataclass(frozen=True)
class DecisionAttempt:
    invoked: bool
    decision: ProductDecision | None
    error: str = ""


def validate_decision(raw: Any) -> ProductDecision:
    """Validate the pinned ``decide`` output; raises ProductRuntimeError."""
    if not isinstance(raw, dict):
        raise ProductRuntimeError("decide returned a non-object")
    unknown = set(raw) - _DECISION_FIELDS
    if unknown:
        raise ProductRuntimeError(f"decide returned unknown fields {sorted(unknown)}")
    if raw.get("error"):
        raise ProductRuntimeError(f"decide error: {str(raw['error'])[:100]}")
    if raw.get("contract_version") != DECISION_CONTRACT_VERSION:
        raise ProductRuntimeError("decide returned an unsupported contract version")
    rule_id = raw.get("rule_id")
    if not isinstance(rule_id, str) or not rule_id:
        raise ProductRuntimeError("decide returned no rule id")
    approval = raw.get("approval_required")
    if approval not in (True, False, None):
        raise ProductRuntimeError("decide returned an invalid approval flag")
    channel = raw.get("approval_channel")
    if channel is not None and (not isinstance(channel, str)
                                or not _CHANNEL_RE.fullmatch(channel)):
        raise ProductRuntimeError("decide returned an invalid approval channel")
    if approval is True and not channel:
        raise ProductRuntimeError("decide requires approval without a channel")
    reason = raw.get("reason") or ""
    if not isinstance(reason, str):
        raise ProductRuntimeError("decide returned an invalid reason")
    return ProductDecision(rule_id=rule_id, approval_required=approval,
                           approval_channel=channel, reason=reason[:300])


def invoke_decide(pinned: PinnedProduct, request: dict[str, Any]) -> DecisionAttempt:
    """Enter the pinned decision entry, recording invocation separately from validity."""
    decide = getattr(pinned.module, "decide", None)
    if not callable(decide):
        return DecisionAttempt(False, None, "release artifact is missing decide")
    try:
        raw = decide(dict(request or {}))
    except Exception as e:
        return DecisionAttempt(True, None, f"decide raised {type(e).__name__}")
    try:
        return DecisionAttempt(True, validate_decision(raw), "")
    except ProductRuntimeError as e:
        return DecisionAttempt(True, None, str(e)[:200])


def load_pinned_product(repo: ProductRepository, *, version: str, commit: str,
                        identity: str, expected_rules: list[dict[str, Any]],
                        expected_digest: str, cache_root: Path) -> PinnedProduct:
    """Load the exact release commit after checking every persisted guarantee."""
    if not commit or len(commit) < 12:
        raise ProductRuntimeError("release commit is missing")
    if not identity:
        raise ProductRuntimeError("release identity is missing")
    cache_key = (identity, version, commit)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached

    if repo._git("cat-file", "-e", f"{commit}^{{commit}}", check=False).returncode != 0:
        raise ProductRuntimeError(f"commit {commit} is not in the product repository")
    desk = repo._git("show", f"{commit}:desk.py", check=False)
    policy = repo._git("show", f"{commit}:policy.json", check=False)
    if desk.returncode != 0 or policy.returncode != 0:
        raise ProductRuntimeError("release commit is missing desk.py or policy.json")

    digest = content_digest(desk.stdout, policy.stdout)
    if not expected_digest:
        raise ProductRuntimeError("release provenance has no artifact digest")
    if digest != expected_digest:
        raise ProductRuntimeError("release artifact digest does not match provenance")
    try:
        record = json.loads(policy.stdout)
    except Exception as e:
        raise ProductRuntimeError("release policy.json is invalid") from e
    if str(record.get("product_id") or "") != identity:
        raise ProductRuntimeError("release identity does not match the product")
    if _canonical(record.get("client_rules") or []) != _canonical(expected_rules or []):
        raise ProductRuntimeError("release rules do not match the active policy")

    workdir = Path(cache_root) / f"{identity}-{commit[:12]}"
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "desk.py").write_text(desk.stdout, encoding="utf-8")
    (workdir / "policy.json").write_text(policy.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(
        f"pinned_product_{hashlib.sha256((identity + commit).encode()).hexdigest()[:12]}",
        workdir / "desk.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if str(getattr(module, "CONTRACT_VERSION", "")) != CONTRACT_VERSION:
        raise ProductRuntimeError("release artifact has an unsupported entry contract")
    for name in ENTRY_FUNCTIONS:
        if not callable(getattr(module, name, None)):
            raise ProductRuntimeError(f"release artifact is missing entry point {name}")
    pinned = PinnedProduct(identity=identity, version=version, commit=commit,
                           repo_url=repo.url, digest=digest, module=module)
    with _CACHE_LOCK:
        _CACHE[cache_key] = pinned
    return pinned
