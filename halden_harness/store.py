from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from typing import Any

from .util import json_dumps, json_default, utc_now_iso


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    run_id TEXT,
    kind TEXT,
    product_id TEXT,
    client_name TEXT,
    request_text TEXT,
    world_json TEXT,
    virtual_now TEXT,
    state TEXT,
    stage TEXT,
    note TEXT,
    release_version TEXT,
    response_json TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id TEXT PRIMARY KEY,
    product_id TEXT,
    kind TEXT,
    virtual_now TEXT,
    payload_json TEXT,
    status TEXT,
    result_json TEXT,
    served_by_version TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS webhooks (
    webhook_id TEXT PRIMARY KEY,
    event_type TEXT,
    logical_key TEXT,
    body_json TEXT,
    received_at TEXT,
    processed INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0,
    last_error TEXT,
    result_json TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    product_id TEXT,
    order_id TEXT,
    ticket_id TEXT,
    context_json TEXT,
    amount TEXT,
    status TEXT,
    idempotency_key TEXT,
    decision_by TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS financial_actions (
    action_key TEXT PRIMARY KEY,
    product_id TEXT,
    order_id TEXT,
    ticket_id TEXT,
    action_type TEXT,
    amount TEXT,
    idempotency_key TEXT,
    status TEXT,
    result_json TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS financial_claims (
    claim_key TEXT PRIMARY KEY,
    action_key TEXT,
    action_type TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS logical_decisions (
    logical_key TEXT PRIMARY KEY,
    product_id TEXT,
    request_id TEXT,
    policy_version TEXT,
    result_json TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS releases (
    product_id TEXT,
    version TEXT,
    order_id TEXT,
    run_id TEXT,
    seq INTEGER,
    active INTEGER DEFAULT 0,
    record_json TEXT,
    created_at TEXT,
    PRIMARY KEY (product_id, version)
);
CREATE TABLE IF NOT EXISTS policies (
    product_id TEXT,
    version TEXT,
    config_json TEXT,
    active INTEGER DEFAULT 0,
    created_at TEXT,
    PRIMARY KEY (product_id, version)
);
CREATE TABLE IF NOT EXISTS change_orders (
    order_id TEXT PRIMARY KEY,
    product_id TEXT,
    base_version TEXT,
    target_version TEXT,
    commit_sha TEXT,
    endpoints_json TEXT,
    config_json TEXT,
    parsed_json TEXT,
    state TEXT,
    report_attempts INTEGER DEFAULT 0,
    report_seq INTEGER,
    report_json TEXT,
    last_error TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT,
    persona_id TEXT,
    name TEXT,
    question TEXT,
    reply TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    order_id TEXT,
    product_id TEXT,
    event TEXT,
    data_json TEXT
);
CREATE TABLE IF NOT EXISTS pending_tasks (
    task_key TEXT PRIMARY KEY,
    kind TEXT,
    payload_json TEXT,
    status TEXT DEFAULT 'pending',
    attempts INTEGER DEFAULT 0,
    last_error TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS offers (
    offer_key TEXT PRIMARY KEY,
    state_json TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_deliveries_product ON deliveries(product_id);
CREATE INDEX IF NOT EXISTS idx_webhooks_logical ON webhooks(logical_key);
CREATE INDEX IF NOT EXISTS idx_rel_product ON releases(product_id);
CREATE INDEX IF NOT EXISTS idx_pol_product ON policies(product_id);
CREATE INDEX IF NOT EXISTS idx_change_product ON change_orders(product_id);
CREATE INDEX IF NOT EXISTS idx_change_state ON change_orders(state);
"""


DIAGNOSTIC_REDACTED = "[redacted]"

_SAFE_TEXT_KEYS = frozenset({
    "action", "action_type", "tool", "status", "version", "target", "base",
    "restored_version", "capability", "required_action", "persona", "rule_kind",
    "surface", "kind", "outcome", "decision", "reason", "request_id", "week",
    "type", "shape", "reviewer", "approval_id", "local_approval_id", "ignored",
    "external_report", "reported_to_platform", "event", "rule_id", "threshold",
    "currency", "currency_symbol", "approval_channel", "client_profile",
    "approval_threshold_source", "active_version", "from_day", "to_day", "time",
})


def redact_text(value: Any) -> Any:
    return DIAGNOSTIC_REDACTED if isinstance(value, str) and value else value


def redact_payload(value: Any, key: str = "", depth: int = 0) -> Any:
    """Keep keys, types and safe metadata; redact free-text values."""
    if key == "structure":
        return value
    if depth > 5:
        return type(value).__name__
    if isinstance(value, dict):
        return {str(k): redact_payload(v, str(k), depth + 1)
                for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [redact_payload(v, key, depth + 1) for v in value[:20]]
    if isinstance(value, str):
        return value if key in _SAFE_TEXT_KEYS and len(value) <= 300 else DIAGNOSTIC_REDACTED
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return type(value).__name__


def redact_world(world: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in (world or {}).items():
        name = str(k).lower()
        if isinstance(v, str) and any(h in name for h in ("token", "secret", "key", "password")):
            out[str(k)] = DIAGNOSTIC_REDACTED
        elif isinstance(v, (dict, list)):
            out[str(k)] = redact_payload(v)
        else:
            out[str(k)] = v
    return out


def redact_policy_record(record: dict[str, Any]) -> dict[str, Any]:
    out = dict(record or {})
    rules = out.get("client_rules")
    if isinstance(rules, list):
        cleaned = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            r = dict(rule)
            for field in ("text", "source"):
                if r.get(field):
                    r[field] = DIAGNOSTIC_REDACTED
            cleaned.append(r)
        out["client_rules"] = cleaned
    return out


class Store:
    def __init__(self, db_path: Path | str, *, diagnostic: bool = False):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.diagnostic = diagnostic
        # Secrets needed only by the live process; never written in diagnostic mode.
        self._runtime_world: dict[str, dict[str, Any]] = {}
        self._init()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init(self) -> None:
        with self._lock:
            with self._connection() as c:
                c.executescript(SCHEMA)

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self._lock:
            with self._connection() as c:
                c.execute(sql, params)

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            with self._connection() as c:
                row = c.execute(sql, params).fetchone()
                return dict(row) if row else None

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            with self._connection() as c:
                rows = c.execute(sql, params).fetchall()
                return [dict(r) for r in rows]

    # Orders
    def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM orders WHERE order_id=?", (order_id,))
        if row and self.diagnostic and order_id in self._runtime_world:
            row["world_json"] = json_dumps(self._runtime_world[order_id])
        return row

    def runtime_world(self, order_id: str, stored_json: str | None) -> dict[str, Any]:
        """World configuration for the live process (memory in diagnostic mode)."""
        if self.diagnostic and order_id in self._runtime_world:
            return dict(self._runtime_world[order_id])
        try:
            data = json.loads(stored_json or "{}")
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    def create_order(self, order: dict[str, Any], response: dict[str, Any]) -> bool:
        now = utc_now_iso()
        world = order.get("world") or {}
        request_text = order.get("request_text")
        if self.diagnostic:
            self._runtime_world[str(order["order_id"])] = dict(world) if isinstance(world, dict) else {}
            world = redact_world(self._runtime_world[str(order["order_id"])])
            request_text = redact_text(request_text)
        with self._lock:
            with self._connection() as c:
                cur = c.execute(
                    """INSERT OR IGNORE INTO orders
                    (order_id, run_id, kind, product_id, client_name, request_text, world_json,
                     virtual_now, state, stage, note, release_version, response_json, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        order["order_id"], order.get("run_id"), order.get("kind"), order.get("product_id"),
                        order.get("client_name"), request_text, json_dumps(world),
                        order.get("virtual_now"), "queued", "queued", "", None,
                        json_dumps(response), now, now,
                    ),
                )
                return cur.rowcount > 0

    def update_order(self, order_id: str, **fields: Any) -> None:
        if not fields:
            return
        if self.diagnostic and "note" in fields:
            fields["note"] = redact_text(fields["note"])
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = tuple(fields.values()) + (order_id,)
        self.execute(f"UPDATE orders SET {cols} WHERE order_id=?", vals)

    # Change orders (recoverable report/reconcile state machine)
    def create_change_order(self, record: dict[str, Any]) -> None:
        if self.diagnostic:
            record = dict(record)
            try:
                record["config_json"] = json_dumps(
                    redact_policy_record(json.loads(record.get("config_json") or "{}")))
            except Exception:
                record["config_json"] = json_dumps({})
            for name in ("last_error", "report_json"):
                if record.get(name):
                    record[name] = redact_text(record[name])
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute(
                    """INSERT OR IGNORE INTO change_orders
                    (order_id, product_id, base_version, target_version, commit_sha, endpoints_json,
                     config_json, parsed_json, state, report_attempts, report_seq, report_json,
                     last_error, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record.get("order_id"), record.get("product_id"),
                        record.get("base_version"), record.get("target_version"),
                        record.get("commit_sha"), json_dumps(record.get("endpoints") or {}),
                        record.get("config_json"), record.get("parsed_json"),
                        record.get("state") or "prepared",
                        int(record.get("report_attempts") or 0),
                        record.get("report_seq"), record.get("report_json"),
                        record.get("last_error"), now, now,
                    ),
                )

    def get_change_order(self, order_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM change_orders WHERE order_id=?", (order_id,))

    def update_change_order(self, order_id: str, **fields: Any) -> None:
        if not fields:
            return
        if self.diagnostic:
            if fields.get("config_json"):
                try:
                    fields["config_json"] = json_dumps(
                        redact_policy_record(json.loads(fields["config_json"])))
                except Exception:
                    fields["config_json"] = json_dumps({})
            for name in ("last_error", "report_json"):
                if fields.get(name):
                    fields[name] = redact_text(fields[name])
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = tuple(fields.values()) + (order_id,)
        self.execute(f"UPDATE change_orders SET {cols} WHERE order_id=?", vals)

    def pending_change_orders(self) -> list[dict[str, Any]]:
        return self.query_all(
            "SELECT * FROM change_orders WHERE state NOT IN "
            "('confirmed','failed','needs_review','rejected','rules_active') ORDER BY created_at"
        )

    def activate_change_policy(self, order_id: str, product_id: str, version: str) -> None:
        """Switch the active policy and record activation in one transaction."""
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute("UPDATE policies SET active=0 WHERE product_id=?", (product_id,))
                cur = c.execute(
                    "UPDATE policies SET active=1 WHERE product_id=? AND version=?",
                    (product_id, version),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"cannot activate missing policy {product_id} {version}")
                c.execute(
                    "UPDATE change_orders SET state='activated', updated_at=? WHERE order_id=?",
                    (now, order_id),
                )

    # Deliveries
    def get_delivery(self, request_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM deliveries WHERE request_id=?", (request_id,))

    def save_delivery(self, request_id: str, product_id: str, kind: str, virtual_now: str,
                      payload: Any, result: dict[str, Any]) -> None:
        if self.diagnostic:
            payload = redact_payload(payload)
            result = {"status": result.get("status"),
                      "served_by_version": result.get("served_by_version")}
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute(
                    """INSERT INTO deliveries
                    (request_id, product_id, kind, virtual_now, payload_json, status, result_json,
                     served_by_version, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(request_id) DO UPDATE SET
                      status=excluded.status, result_json=excluded.result_json,
                      served_by_version=excluded.served_by_version, updated_at=excluded.updated_at""",
                    (
                        request_id, product_id, kind, virtual_now, json_dumps(payload),
                        result.get("status"), json_dumps(result), result.get("served_by_version"),
                        now, now,
                    ),
                )

    # Logical (cross-request-id) delivery decisions
    def get_logical_decision(self, logical_key: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM logical_decisions WHERE logical_key=?",
                              (logical_key,))

    def save_logical_decision(self, logical_key: str, product_id: str, request_id: str,
                              policy_version: str, result: dict[str, Any]) -> None:
        if self.diagnostic:
            result = redact_payload(result)
        self.execute(
            "INSERT OR IGNORE INTO logical_decisions "
            "(logical_key, product_id, request_id, policy_version, result_json, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (logical_key, product_id, request_id, policy_version, json_dumps(result),
             utc_now_iso()),
        )

    # Webhooks
    def record_webhook(self, webhook_id: str, event_type: str, logical_key: str, body: Any) -> bool:
        """Return True if newly inserted, False if already recorded."""
        if self.diagnostic:
            body = redact_payload(body)
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                cur = c.execute(
                    """INSERT OR IGNORE INTO webhooks
                    (webhook_id, event_type, logical_key, body_json, received_at, processed)
                    VALUES (?,?,?,?,?,0)""",
                    (webhook_id, event_type, logical_key, json_dumps(body), now),
                )
                if cur.rowcount == 0:
                    return False
                # If this logical event was already processed under another webhook-id,
                # mark this one processed too without re-running side effects.
                prior = c.execute(
                    "SELECT 1 FROM webhooks WHERE logical_key=? AND processed=1 AND webhook_id<>? LIMIT 1",
                    (logical_key, webhook_id),
                ).fetchone()
                if prior:
                    c.execute("UPDATE webhooks SET processed=1, result_json=? WHERE webhook_id=?",
                              (json_dumps({"deduplicated": True}), webhook_id))
                return True

    def mark_webhook(self, webhook_id: str, processed: bool, result: Any = None, error: str | None = None) -> None:
        if self.diagnostic:
            result = redact_payload(result)
            error = redact_text(error)
        self.execute(
            """UPDATE webhooks SET processed=?, result_json=?, last_error=?,
               attempts=attempts+1 WHERE webhook_id=?""",
            (1 if processed else 0, json_dumps(result) if result is not None else None, error, webhook_id),
        )

    def pending_webhooks(self) -> list[dict[str, Any]]:
        return self.query_all("SELECT * FROM webhooks WHERE processed=0 ORDER BY received_at")

    # Approvals
    def save_approval(self, approval: dict[str, Any]) -> None:
        if self.diagnostic:
            approval = dict(approval)
            approval["context"] = redact_payload(approval.get("context") or {})
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute(
                    """INSERT INTO approvals
                    (approval_id, product_id, order_id, ticket_id, context_json, amount, status,
                     idempotency_key, decision_by, created_at, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(approval_id) DO NOTHING""",
                    (
                        approval["approval_id"], approval.get("product_id"), approval.get("order_id"),
                        approval.get("ticket_id"), json_dumps(approval.get("context", {})),
                        str(approval.get("amount")), approval.get("status", "pending"),
                        approval.get("idempotency_key"), approval.get("decision_by"), now, now,
                    ),
                )

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))

    def update_approval(self, approval_id: str, **fields: Any) -> None:
        if self.diagnostic and fields.get("context_json"):
            try:
                fields["context_json"] = json_dumps(redact_payload(json.loads(fields["context_json"])))
            except Exception:
                fields["context_json"] = json_dumps({})
        fields["updated_at"] = utc_now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE approvals SET {cols} WHERE approval_id=?", tuple(fields.values()) + (approval_id,))

    def all_approvals(self) -> list[dict[str, Any]]:
        return self.query_all("SELECT * FROM approvals ORDER BY created_at")

    def find_approval_by_external_id(self, external_id: str) -> dict[str, Any] | None:
        if not external_id:
            return None
        for row in self.all_approvals():
            try:
                ctx = json.loads(row.get("context_json") or "{}")
            except Exception:
                ctx = {}
            if str(ctx.get("external_approval_id") or "") == external_id:
                return row
        return None

    # Financial actions (local exactly-once ledger)
    def activate_reviewed_change(self, *, order_id: str, product_id: str, version: str,
                                 config_json: str, release: dict[str, Any],
                                 reviewer: str, run_id: str | None = None,
                                 seq: int | None = None, note: str = "",
                                 approved_rule_ids: list[str] | None = None,
                                 approved_rule_kinds: list[str] | None = None,
                                 excluded_rules: list[dict[str, Any]] | None = None) -> None:
        """Install a reviewed policy, its release record and change state atomically."""
        now = utc_now_iso()
        provenance = release.get("provenance") if isinstance(release.get("provenance"), dict) else {}
        with self._lock:
            with self._connection() as c:
                c.execute("UPDATE policies SET active=0 WHERE product_id=?", (product_id,))
                c.execute(
                    """INSERT INTO policies (product_id, version, config_json, active, created_at)
                       VALUES (?,?,?,1,?)
                       ON CONFLICT(product_id, version) DO UPDATE SET
                         config_json=excluded.config_json, active=1""",
                    (product_id, version, config_json, now),
                )
                c.execute("UPDATE releases SET active=0 WHERE product_id=?", (product_id,))
                c.execute(
                    """INSERT INTO releases
                       (product_id, version, order_id, run_id, seq, active, record_json, created_at)
                       VALUES (?,?,?,?,?,1,?,?)
                       ON CONFLICT(product_id, version) DO UPDATE SET
                         seq=excluded.seq, active=1, record_json=excluded.record_json""",
                    (product_id, version, order_id, run_id, seq, json_dumps(release), now),
                )
                c.execute(
                    "UPDATE change_orders SET state='rules_active', last_error=NULL, updated_at=? "
                    "WHERE order_id=?", (now, order_id))
                c.execute(
                    "UPDATE orders SET state='deploying', stage='change_rules_active', note=?, "
                    "updated_at=? WHERE order_id=?",
                    (note or (f"Reviewed rules released with product commit "
                              f"{provenance.get('commit_sha') or 'unknown'}; platform change report not sent."),
                     now, order_id))
                c.execute(
                    "INSERT INTO audit (ts, order_id, product_id, event, data_json) "
                    "VALUES (?,?,?,?,?)",
                    (now, order_id, product_id, "change_review_approved", json_dumps({
                        "reviewer": reviewer, "version": version,
                        "commit_sha": provenance.get("commit_sha"),
                        "repo_url": provenance.get("repo_url"),
                        "checks": provenance.get("checks"),
                        "remote_verified": provenance.get("remote_verified"),
                        "verified_sha": provenance.get("verified_sha"),
                        "approved_rule_ids": list(approved_rule_ids or []),
                        "approved_rule_kinds": list(approved_rule_kinds or []),
                        "excluded_rules": list(excluded_rules or []),
                    })),
                )

    def get_action(self, action_key: str) -> dict[str, Any] | None:
        return self.query_one("SELECT * FROM financial_actions WHERE action_key=?", (action_key,))

    def begin_action(self, action_key: str, product_id: str, order_id: str, ticket_id: str,
                     action_type: str, amount: str, idempotency_key: str) -> dict[str, Any] | None:
        """Atomically reserve an action. Returns existing completed row if present."""
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                existing = c.execute("SELECT * FROM financial_actions WHERE action_key=?", (action_key,)).fetchone()
                if existing:
                    return dict(existing)
                c.execute(
                    """INSERT INTO financial_actions
                    (action_key, product_id, order_id, ticket_id, action_type, amount, idempotency_key,
                     status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (action_key, product_id, order_id, ticket_id, action_type, amount, idempotency_key, "pending", now, now),
                )
                return None

    def finish_action(self, action_key: str, status: str, result: Any = None) -> None:
        if self.diagnostic:
            result = redact_payload(result)
        self.execute(
            "UPDATE financial_actions SET status=?, result_json=?, updated_at=? WHERE action_key=?",
            (status, json_dumps(result), utc_now_iso(), action_key),
        )

    def claim_financial_action(self, claim_key: str, action_key: str, action_type: str) -> str:
        """Atomically claim one business identity for one money action type.

        Returns ``claimed`` (first action), ``same`` (retry of the same action)
        or ``conflict`` (another action already owns this business identity).
        The primary-key insert is the atomic gate; the row is read in the same
        transaction after the insert attempt.
        """
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                cur = c.execute(
                    """INSERT OR IGNORE INTO financial_claims
                       (claim_key, action_key, action_type, created_at, updated_at)
                       VALUES (?,?,?,?,?)""",
                    (claim_key, action_key, action_type, now, now),
                )
                if cur.rowcount > 0:
                    return "claimed"
                row = c.execute(
                    "SELECT action_key, action_type FROM financial_claims WHERE claim_key=?",
                    (claim_key,),
                ).fetchone()
                if row and str(row["action_key"]) == action_key:
                    return "same"
                return "conflict"

    # Releases and policies
    def add_release(self, product_id: str, version: str, order_id: str, run_id: str | None,
                    seq: int | None, record: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute("UPDATE releases SET active=0 WHERE product_id=?", (product_id,))
                c.execute(
                    """INSERT INTO releases (product_id, version, order_id, run_id, seq, active, record_json, created_at)
                    VALUES (?,?,?,?,?,1,?,?)
                    ON CONFLICT(product_id, version) DO UPDATE SET
                      seq=excluded.seq, active=1, record_json=excluded.record_json""",
                    (product_id, version, order_id, run_id, seq, json_dumps(record), now),
                )

    def add_policy(self, product_id: str, version: str, config_json: str, active: bool) -> None:
        if self.diagnostic:
            try:
                config_json = json_dumps(redact_policy_record(json.loads(config_json or "{}")))
            except Exception:
                config_json = json_dumps({})
        now = utc_now_iso()
        with self._lock:
            with self._connection() as c:
                c.execute(
                    """INSERT INTO policies (product_id, version, config_json, active, created_at)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(product_id, version) DO UPDATE SET config_json=excluded.config_json""",
                    (product_id, version, config_json, 1 if active else 0, now),
                )

    def activate_policy(self, product_id: str, version: str) -> None:
        with self._lock:
            with self._connection() as c:
                c.execute("UPDATE policies SET active=0 WHERE product_id=?", (product_id,))
                c.execute("UPDATE policies SET active=1 WHERE product_id=? AND version=?", (product_id, version))

    def deactivate_policy(self, product_id: str) -> None:
        self.execute("UPDATE policies SET active=0 WHERE product_id=?", (product_id,))

    def active_policy(self, product_id: str) -> dict[str, Any] | None:
        return self.query_one(
            "SELECT * FROM policies WHERE product_id=? AND active=1 ORDER BY created_at DESC LIMIT 1",
            (product_id,),
        )

    # Conversations and audit
    def add_conversation(self, order_id: str, persona_id: str, name: str, question: str, reply: str) -> None:
        if self.diagnostic:
            question = redact_text(question)
            reply = redact_text(reply)
        self.execute(
            "INSERT INTO conversations (order_id, persona_id, name, question, reply, created_at) VALUES (?,?,?,?,?,?)",
            (order_id, persona_id, name, question, reply, utc_now_iso()),
        )

    def get_conversations(self, order_id: str) -> list[dict[str, Any]]:
        return self.query_all("SELECT * FROM conversations WHERE order_id=? ORDER BY id", (order_id,))

    def audit(self, event: str, data: Any = None, order_id: str | None = None, product_id: str | None = None) -> None:
        if self.diagnostic:
            data = redact_payload(data)
        self.execute(
            "INSERT INTO audit (ts, order_id, product_id, event, data_json) VALUES (?,?,?,?,?)",
            (utc_now_iso(), order_id, product_id, event, json_dumps(data or {})),
        )

    # Pending tasks
    def save_pending_task(self, task_key: str, kind: str, payload: Any) -> None:
        if self.diagnostic:
            payload = redact_payload(payload)
        now = utc_now_iso()
        self.execute(
            """INSERT INTO pending_tasks (task_key, kind, payload_json, status, created_at, updated_at)
               VALUES (?,?,?,'pending',?,?)
               ON CONFLICT(task_key) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
            (task_key, kind, json_dumps(payload), now, now),
        )

    def pending_tasks(self, kind: str | None = None) -> list[dict[str, Any]]:
        if kind:
            return self.query_all("SELECT * FROM pending_tasks WHERE status='pending' AND kind=? ORDER BY created_at", (kind,))
        return self.query_all("SELECT * FROM pending_tasks WHERE status='pending' ORDER BY created_at")

    def finish_pending_task(self, task_key: str, status: str = "done", error: str | None = None) -> None:
        self.execute(
            "UPDATE pending_tasks SET status=?, attempts=attempts+1, last_error=?, updated_at=? WHERE task_key=?",
            (status, error, utc_now_iso(), task_key),
        )

    # Pending offers / follow-up context
    def get_offer(self, offer_key: str) -> dict[str, Any] | None:
        row = self.query_one("SELECT * FROM offers WHERE offer_key=?", (offer_key,))
        if not row:
            return None
        try:
            return json.loads(row["state_json"])
        except Exception:
            return None

    def save_offer(self, offer_key: str, state: Any) -> None:
        if self.diagnostic:
            state = redact_payload(state)
        self.execute(
            """INSERT INTO offers (offer_key, state_json, updated_at) VALUES (?,?,?)
               ON CONFLICT(offer_key) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at""",
            (offer_key, json_dumps(state), utc_now_iso()),
        )

    def delete_offer(self, offer_key: str) -> None:
        self.execute("DELETE FROM offers WHERE offer_key=?", (offer_key,))
