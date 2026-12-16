from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

from .desk import RefundDesk
from .discovery import is_halden_order, run_discovery
from .mcp_client import McpAuthError
from .policy import (
    PolicyConfig, apply_change_request, next_minor_version,
)
from .selftest import run_self_checks
from .store import Store
from .util import json_dumps, parse_dt, utc_now_iso
from .webhook import extract_event_from_relay_item, logical_event_key
from .world import WorldClient, WorldError, WorldTransientError, WorldToolError


def _git_sha() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, timeout=5)
        return out.decode().strip()
    except Exception:
        return ""


def _repo_url() -> str:
    return "https://github.com/tigrem/delivery-harness"


# A change order is recoverable until it is confirmed or definitively rejected.
CHANGE_TERMINAL_STATES = {"confirmed", "failed"}
# Bound automatic re-reports across restarts; report_change_live has no documented
# idempotency key, so each retry is a possible duplicate at the platform.
CHANGE_MAX_REPORT_ATTEMPTS = 5


def _report_error_outcome(exc: Exception) -> str:
    """Classify a report_change_live error without assuming a failed HTTP response
    proves the platform did not apply the change.

    Returns "duplicate" (platform already has the release), "rejected" (the request
    was refused before it could be applied), or "unknown" (may have been applied).
    """
    msg = str(exc or "").lower()
    if isinstance(exc, McpAuthError):
        return "rejected"
    if isinstance(exc, WorldToolError):
        if any(h in msg for h in ("already", "duplicate", "exists", "conflict", "idempotent")):
            return "duplicate"
        if any(h in msg for h in (
            "invalid", "validation", "required", "unauthorized", "forbidden", "permission",
            "unknown tool", "not found", "no such", "pattern", "maxlength", "minlength",
            "unexpected", "unsupported", "missing",
        )):
            return "rejected"
    return "unknown"


class Orchestrator:
    def __init__(self, store: Store, artifacts_dir: Path, *, max_workers: int = 8):
        self.store = store
        self.artifacts_dir = artifacts_dir
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.desk = RefundDesk(store, artifacts_dir)
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="harness-order")
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.RLock()
        self._product_locks: dict[str, threading.Lock] = {}
        self._product_locks_guard = threading.Lock()

    def _product_lock(self, product_id: str) -> threading.Lock:
        """One change-order pipeline at a time per product.

        Without this, two concurrent change orders both read the same base version,
        both build the same next version and both report it live.
        """
        with self._product_locks_guard:
            lock = self._product_locks.get(product_id)
            if lock is None:
                lock = threading.Lock()
                self._product_locks[product_id] = lock
            return lock

    # ---------- ledger / artifacts ----------
    def _ledger(self, record: dict[str, Any]) -> None:
        record = {"ts": utc_now_iso(), **record}
        try:
            p = self.artifacts_dir / "ledger.jsonl"
            with p.open("a", encoding="utf-8") as f:
                f.write(json_dumps(record) + "\n")
        except Exception:
            pass

    def _write_json(self, path: Path, obj: Any) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json_dumps(obj, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _stage(self, *, product_id: str, order_id: str, stage: str, version: str,
               outcome: str, duration_s: float, detail: str = "") -> None:
        self._ledger({
            "product_id": product_id, "order_id": order_id, "stage": stage,
            "harness": "deterministic-python", "model": None, "tokens": 0,
            "cost_usd": 0, "duration_s": round(duration_s, 4), "outcome": outcome,
            "version": version, "commit": _git_sha(), "detail": detail,
        })

    # ---------- order submission ----------
    def start_new_order(self, order_id: str) -> None:
        self._pool.submit(self._process_new_order, order_id)

    def start_change_order(self, order_id: str) -> None:
        self._pool.submit(self._process_change_order, order_id)

    def _world_from_order(self, row: dict[str, Any], token_key: str = "factory_token") -> WorldClient:
        world = json.loads(row.get("world_json") or "{}")
        mcp_url = world.get("mcp_url") or ""
        token = world.get(token_key) or world.get("app_token") or world.get("factory_token") or ""
        if not mcp_url:
            raise WorldError("submit_order world missing mcp_url")
        return WorldClient(mcp_url, token, artifacts_dir=self.artifacts_dir, label=token_key)

    def _process_new_order(self, order_id: str) -> None:
        row = self.store.get_order(order_id)
        if not row:
            return
        product_id = row.get("product_id") or order_id
        run_id = row.get("run_id") or ""
        virtual_now = row.get("virtual_now") or utc_now_iso()
        client_name = row.get("client_name") or ""
        request_text = row.get("request_text") or ""
        self.store.audit("order_processing_started", {"kind": "new_product"}, order_id=order_id, product_id=product_id)
        world: WorldClient | None = None
        try:
            t0 = time.monotonic()
            self.store.update_order(order_id, state="discovering", stage="discovery")
            world = self._world_from_order(row, "factory_token")
            view, base_cfg, mold = run_discovery(
                world, self.store, order_id=order_id, product_id=product_id,
                client_name=client_name, request_text=request_text,
                artifacts_dir=self.artifacts_dir,
            )
            path = self.artifacts_dir / "views" / f"{order_id}.json"
            self._write_json(path, view)
            self._stage(product_id=product_id, order_id=order_id, stage="analyse+discover",
                        version="1.0.0", outcome="ok", duration_s=time.monotonic() - t0,
                        detail=f"{mold.get('questions_asked', 0)} questions asked")

            # Build stage: turn mold into versioned policy/app registry entry.
            t1 = time.monotonic()
            self.store.update_order(order_id, state="building", stage="implement")
            build_manifest = {
                "product_id": product_id, "version": "1.0.0", "built_at": utc_now_iso(),
                "engine": "halden_harness.desk.RefundDesk", "policy": base_cfg.to_dict(),
                "mold_schema": mold.get("schema"), "rules": [f"R{i}" for i in range(1, 13)],
                "deterministic": True, "model_used": False, "test_mode": True,
            }
            self._write_json(self.artifacts_dir / "builds" / product_id / "1.0.0.json", build_manifest)
            self.store.add_policy(product_id, "1.0.0", json_dumps(base_cfg.to_dict()), active=False)
            self._stage(product_id=product_id, order_id=order_id, stage="plan+implement",
                        version="1.0.0", outcome="ok", duration_s=time.monotonic() - t1,
                        detail="deterministic Decimal policy engine built from mold")

            # Test stage: self-checks / gate plus practice service reset.
            t2 = time.monotonic()
            self.store.update_order(order_id, state="testing", stage="evaluate")
            gate = run_self_checks(base_cfg)
            if not gate.get("passed"):
                raise RuntimeError(f"self-checks failed: {gate.get('failures')}")
            practice_note = "practice_reset ok"
            try:
                world.practice_reset()
            except WorldTransientError as e:
                practice_note = f"practice_reset transient: {e}"
                self.store.audit("practice_reset_error", {"error": str(e)}, order_id=order_id, product_id=product_id)
            except WorldError as e:
                practice_note = f"practice_reset error: {e}"
                self.store.audit("practice_reset_error", {"error": str(e)}, order_id=order_id, product_id=product_id)
            gate_record = {"product_id": product_id, "version": "1.0.0", "ts": utc_now_iso(),
                           "checks_passed": gate.get("passed"), "checks": gate.get("checks"),
                           "practice_reset": practice_note}
            self._write_json(self.artifacts_dir / "gates" / f"{product_id}-1.0.0.json", gate_record)
            self._stage(product_id=product_id, order_id=order_id, stage="evaluate+gate",
                        version="1.0.0", outcome="passed" if gate.get("passed") else "failed",
                        duration_s=time.monotonic() - t2, detail=practice_note)

            # Deploy stage: activate the policy just before releasing so the first delivery is served.
            t3 = time.monotonic()
            self.store.update_order(order_id, state="deploying", stage="deploy")
            self.store.activate_policy(product_id, "1.0.0")
            release = {
                "version": "1.0.0",
                "product_id": product_id,
                "repo_url": _repo_url(),
                "commit_sha": _git_sha(),
                "notes": ("Halden Trail refund desk: deterministic Decimal policy engine implementing "
                          "R1-R12, approval limit $250, $8 label fee, test mode only; built via discovery mold."),
            }
            mark_res = world.mark_build_complete(order_id, release)
            if isinstance(mark_res, dict) and isinstance(mark_res.get("release"), dict):
                mark_res = {**mark_res, **mark_res["release"]}
            seq = mark_res.get("seq") if isinstance(mark_res, dict) else None
            self.store.add_release(product_id, "1.0.0", order_id, run_id, seq, release)
            self.store.update_order(order_id, state="live", stage="live", release_version="1.0.0",
                                    note="Initial release live.")
            self._write_json(
                self.artifacts_dir / "releases" / f"{product_id}-1.0.0.json",
                {"product_id": product_id, "version": "1.0.0", "order_id": order_id, "run_id": run_id,
                 "seq": seq, "release": release, "mark_build_complete_response": mark_res,
                 "ts": utc_now_iso()},
            )
            self._stage(product_id=product_id, order_id=order_id, stage="deploy+release",
                        version="1.0.0", outcome="ok", duration_s=time.monotonic() - t3,
                        detail=f"mark_build_complete seq={seq}")
            self.store.audit("release_live", {"version": "1.0.0", "seq": seq},
                             order_id=order_id, product_id=product_id)
        except Exception as e:
            self.store.update_order(order_id, state="failed", note=str(e)[:500])
            self.store.audit("order_failed", {"error": str(e)}, order_id=order_id, product_id=product_id)
        finally:
            if world:
                try:
                    world.close()
                except Exception:
                    pass

    def _process_change_order(self, order_id: str) -> None:
        row = self.store.get_order(order_id)
        if not row:
            return
        product_id = str(row.get("product_id") or order_id)
        lock = self._product_lock(product_id)
        lock.acquire()
        try:
            change = self.store.get_change_order(order_id)
            if change and str(change.get("state") or "") in CHANGE_TERMINAL_STATES:
                return
            if not change:
                base_row = self._wait_for_change_base(order_id, product_id)
                if not base_row:
                    return
                change = self._prepare_change(row, base_row)
                if not change:
                    return
            self._advance_change(row, change)
        except Exception as e:
            # Never lose a change that may already have reached the platform.
            change = self.store.get_change_order(order_id)
            state = str((change or {}).get("state") or "")
            if change and state not in CHANGE_TERMINAL_STATES:
                self.store.update_order(
                    order_id, state="deploying", stage="change_reconcile_pending",
                    note=f"Change reconciliation pending after error: {str(e)[:400]}",
                )
                self.store.audit("change_reconcile_pending",
                                 {"error": str(e)[:500], "state": state},
                                 order_id=order_id, product_id=product_id)
            else:
                self.store.update_order(order_id, state="failed", note=str(e)[:500])
                self.store.audit("change_failed", {"error": str(e)},
                                 order_id=order_id, product_id=product_id)
        finally:
            lock.release()

    def _wait_for_change_base(self, order_id: str, product_id: str) -> dict[str, Any] | None:
        for _ in range(120):
            base = self.store.active_policy(product_id)
            if base:
                return base
            # If the initial build already failed, no policy will become active;
            # fail change handling promptly instead of blocking a worker for 30s.
            prior = self.store.query_all(
                "SELECT state FROM orders WHERE product_id=? AND kind='new_product' ORDER BY created_at DESC",
                (product_id,),
            )
            if prior and all(str(r.get("state") or "") == "failed" for r in prior):
                self._fail_change_before_candidate(
                    order_id, product_id,
                    "Initial order failed; no live release exists for change order product",
                )
                return None
            time.sleep(0.25)
        self._fail_change_before_candidate(
            order_id, product_id, "No live release exists for change order product"
        )
        return None

    def _fail_change_before_candidate(self, order_id: str, product_id: str, reason: str) -> None:
        self.store.create_change_order({
            "order_id": order_id, "product_id": product_id,
            "state": "failed", "last_error": reason,
        })
        self.store.update_order(order_id, state="failed", stage="change_aborted", note=reason[:500])
        self.store.audit("change_failed_before_candidate", {"error": reason},
                         order_id=order_id, product_id=product_id)

    def _change_endpoints(self, row: dict[str, Any], base_version: str) -> dict[str, str]:
        candidates: dict[str, Any] = {}
        try:
            world_cfg = json.loads(row.get("world_json") or "{}")
        except Exception:
            world_cfg = {}
        if isinstance(world_cfg, dict):
            if isinstance(world_cfg.get("endpoints"), dict):
                candidates.update(world_cfg["endpoints"])
            for src, dst in (("health_url", "health"), ("webhook_url", "webhook"),
                             ("inbound_url", "inbound")):
                if world_cfg.get(src):
                    candidates.setdefault(dst, world_cfg[src])
        rel = self.store.query_one(
            "SELECT record_json FROM releases WHERE product_id=? AND version=?",
            (row.get("product_id"), base_version),
        )
        if rel:
            try:
                rec = json.loads(rel.get("record_json") or "{}")
            except Exception:
                rec = {}
            if isinstance(rec.get("endpoints"), dict):
                for k, v in rec["endpoints"].items():
                    candidates.setdefault(k, v)
        out: dict[str, str] = {}
        for k, v in candidates.items():
            if (isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,40}", k)
                    and isinstance(v, str) and v.startswith("https://") and len(v) <= 492):
                out[k] = v
        return out

    def _prepare_change(self, row: dict[str, Any], base_row: dict[str, Any]) -> dict[str, Any] | None:
        order_id = str(row["order_id"])
        product_id = str(row.get("product_id") or order_id)
        base_version = str(base_row["version"])
        base_cfg = PolicyConfig.from_dict(json.loads(base_row["config_json"]))
        target_version = next_minor_version(base_version)
        t0 = time.monotonic()
        config, parsed_changes = apply_change_request(
            base_cfg, row.get("request_text") or "",
            row.get("virtual_now") or utc_now_iso(), target_version,
        )

        mold_update: dict[str, Any] = {
            "product_id": product_id, "order_id": order_id, "base_version": base_version,
            "new_version": target_version, "change_request": row.get("request_text") or "",
            "virtual_now": row.get("virtual_now"), "received_at": utc_now_iso(),
            "parsed_changes": parsed_changes, "new_policy": config.to_dict(),
        }
        self._write_json(self.artifacts_dir / "molds" / product_id / f"change-{order_id}.json", mold_update)
        self._write_json(self.artifacts_dir / "molds" / product_id / f"{order_id}-v{target_version}.json", mold_update)

        gate = run_self_checks(config)
        if not gate.get("passed"):
            self._fail_change_before_candidate(
                order_id, product_id, f"change self-checks failed: {gate.get('failures')}"
            )
            return None
        self._write_json(
            self.artifacts_dir / "gates" / f"{product_id}-{target_version}.json",
            {"product_id": product_id, "version": target_version, "ts": utc_now_iso(),
             "checks_passed": True, "checks": gate.get("checks"), "parsed_changes": parsed_changes},
        )

        commit = _git_sha()
        endpoints = self._change_endpoints(row, base_version)
        config_json = json_dumps(config.to_dict())
        self.store.create_change_order({
            "order_id": order_id, "product_id": product_id,
            "base_version": base_version, "target_version": target_version,
            "commit_sha": commit or None, "endpoints": endpoints,
            "config_json": config_json, "parsed_json": json_dumps(parsed_changes),
            "state": "prepared",
        })
        # The candidate is registered but stays inactive until the platform confirms the report.
        self.store.add_policy(product_id, target_version, config_json, active=False)
        self.store.update_order(
            order_id, state="deploying", stage="change_candidate_prepared",
            note=(f"Candidate {target_version} prepared; {base_version} stays active until "
                  "report_change_live is confirmed."),
        )
        self._stage(product_id=product_id, order_id=order_id, stage="change_build+gate",
                    version=target_version, outcome="passed", duration_s=time.monotonic() - t0,
                    detail=f"changes={parsed_changes}")
        self.store.audit("change_candidate_prepared",
                         {"base": base_version, "target": target_version,
                          "endpoints": sorted(endpoints)},
                         order_id=order_id, product_id=product_id)
        return self.store.get_change_order(order_id)

    def _advance_change(self, row: dict[str, Any], change: dict[str, Any]) -> None:
        order_id = str(row["order_id"])
        for _ in range(10):
            change = self.store.get_change_order(order_id)
            if not change:
                return
            state = str(change.get("state") or "")
            if state in CHANGE_TERMINAL_STATES:
                return
            if state == "prepared":
                self.store.add_policy(
                    str(change.get("product_id") or row.get("product_id")),
                    str(change.get("target_version") or ""),
                    str(change.get("config_json") or "{}"), active=False,
                )
                if not self._report_change(row, change):
                    return
                continue
            if state == "report_pending":
                if int(change.get("report_attempts") or 0) >= CHANGE_MAX_REPORT_ATTEMPTS:
                    self.store.audit(
                        "change_report_attempts_exhausted",
                        {"target": change.get("target_version"),
                         "attempts": change.get("report_attempts")},
                        order_id=order_id, product_id=change.get("product_id"),
                    )
                    return
                if not self._report_change(row, change):
                    return
                continue
            if state == "reported":
                if not self._activate_change(row, change):
                    return
                continue
            if state == "activated":
                self._finalize_change(row, change)
                return
            return

    def _report_change(self, row: dict[str, Any], change: dict[str, Any]) -> bool:
        order_id = str(row["order_id"])
        product_id = str(row.get("product_id") or order_id)
        target = str(change.get("target_version") or "")
        commit = change.get("commit_sha") or None
        try:
            endpoints = json.loads(change.get("endpoints_json") or "{}")
        except Exception:
            endpoints = {}
        if not isinstance(endpoints, dict):
            endpoints = {}
        attempt = int(change.get("report_attempts") or 0) + 1
        self.store.update_change_order(order_id, state="report_pending",
                                       report_attempts=attempt, last_error=None)
        self.store.update_order(
            order_id, state="deploying", stage="change_report_pending",
            note=(f"Reporting {target} live to the platform; the active policy is unchanged "
                  "until the report is confirmed."),
        )
        world = None
        try:
            try:
                world = self._world_from_order(row, "factory_token")
            except Exception as e:
                self._reject_change(row, change, f"cannot open world: {e}")
                return False
            res: Any = None
            try:
                res = world.report_change_live(order_id, target, commit_sha=commit,
                                               endpoints=endpoints or None)
            except Exception as e:
                outcome = _report_error_outcome(e)
                if outcome == "duplicate":
                    self.store.update_change_order(
                        order_id, state="reported", last_error=str(e)[:500],
                        report_json=json_dumps({"duplicate": True, "error": str(e)[:500]}),
                    )
                    self.store.update_order(
                        order_id, stage="change_reported",
                        note=f"Platform already has {target}; activating without a second report.",
                    )
                    self.store.audit("change_report_duplicate",
                                     {"error": str(e)[:500], "target": target, "attempt": attempt},
                                     order_id=order_id, product_id=product_id)
                    return True
                if outcome == "rejected":
                    self._reject_change(row, change, str(e))
                    return False
                # Unknown outcome: the request may have reached the platform. Keep it pending.
                self.store.update_change_order(order_id, last_error=str(e)[:500])
                self.store.update_order(
                    order_id, state="deploying", stage="change_report_pending",
                    note=(f"Report for {target} has an unknown outcome; will reconcile on restart. "
                          "The last confirmed policy remains active."),
                )
                self.store.audit("change_report_pending",
                                 {"error": str(e)[:500], "target": target, "attempt": attempt},
                                 order_id=order_id, product_id=product_id)
                return False
        finally:
            if world:
                try:
                    world.close()
                except Exception:
                    pass
        seq = res.get("seq") if isinstance(res, dict) else None
        if isinstance(res, dict) and isinstance(res.get("release"), dict):
            res = {**res, **res["release"]}
            seq = res.get("seq", seq)
        self.store.update_change_order(order_id, state="reported", report_seq=seq,
                                       report_json=json_dumps(res), last_error=None)
        self.store.update_order(order_id, stage="change_reported",
                                note=f"Platform confirmed {target}; activating locally.")
        self.store.audit("change_report_confirmed",
                         {"target": target, "seq": seq, "attempt": attempt},
                         order_id=order_id, product_id=product_id)
        return True

    def _reject_change(self, row: dict[str, Any], change: dict[str, Any], reason: str) -> None:
        order_id = str(row["order_id"])
        product_id = str(row.get("product_id") or order_id)
        self.store.update_change_order(order_id, state="failed", last_error=str(reason)[:500])
        self.store.update_order(
            order_id, state="failed", stage="change_report_rejected",
            note=f"Change report rejected; base policy remains active: {str(reason)[:380]}",
        )
        self.store.audit("change_report_rejected",
                         {"error": str(reason)[:500], "target": change.get("target_version")},
                         order_id=order_id, product_id=product_id)

    def _activate_change(self, row: dict[str, Any], change: dict[str, Any]) -> bool:
        order_id = str(row["order_id"])
        product_id = str(row.get("product_id") or order_id)
        target = str(change.get("target_version") or "")
        try:
            self.store.activate_change_policy(order_id, product_id, target)
        except Exception as e:
            self.store.update_order(
                order_id, state="deploying", stage="change_activation_pending",
                note=f"Report confirmed; local activation pending: {str(e)[:400]}",
            )
            self.store.audit("change_activation_pending",
                             {"error": str(e)[:500], "target": target},
                             order_id=order_id, product_id=product_id)
            return False
        self.store.update_order(order_id, stage="change_activated",
                                note=f"{target} activated after confirmed platform report.")
        self.store.audit("change_activated",
                         {"target": target, "previous": change.get("base_version")},
                         order_id=order_id, product_id=product_id)
        return True

    def _finalize_change(self, row: dict[str, Any], change: dict[str, Any]) -> None:
        order_id = str(row["order_id"])
        product_id = str(row.get("product_id") or order_id)
        run_id = str(row.get("run_id") or "")
        target = str(change.get("target_version") or "")
        seq = change.get("report_seq")
        try:
            parsed = json.loads(change.get("parsed_json") or "{}")
        except Exception:
            parsed = {}
        try:
            endpoints = json.loads(change.get("endpoints_json") or "{}")
        except Exception:
            endpoints = {}
        try:
            report_res = json.loads(change.get("report_json") or "null")
        except Exception:
            report_res = None
        release = {
            "version": target, "product_id": product_id, "repo_url": _repo_url(),
            "commit_sha": change.get("commit_sha") or "",
            "notes": ("Holiday policy change: 45-day full-refund window for orders delivered "
                      "Nov 15-Dec 31, 10% late-return store-credit bonus after label fee, "
                      "approval limit $150; other rules unchanged." if parsed.get("recognized")
                      else f"Change order applied from request: {str(row.get('request_text') or '')[:120]}"),
        }
        if endpoints:
            release["endpoints"] = endpoints
        self.store.add_release(product_id, target, order_id, run_id, seq, release)
        self.store.update_order(
            order_id, state="live", stage="live", release_version=target,
            note="Change live via report-first blue-green switch.",
        )
        self._write_json(
            self.artifacts_dir / "releases" / f"{product_id}-{target}.json",
            {"product_id": product_id, "version": target, "order_id": order_id, "run_id": run_id,
             "seq": seq, "release": release, "report_change_live_response": report_res,
             "parsed_changes": parsed, "previous_version": change.get("base_version"),
             "endpoints": endpoints, "ts": utc_now_iso()},
        )
        self.store.update_change_order(order_id, state="confirmed", last_error=None)
        self._stage(product_id=product_id, order_id=order_id, stage="change_deploy+report_live",
                    version=target, outcome="ok", duration_s=0.0,
                    detail=f"report_change_live seq={seq}; active policy switched "
                           f"{change.get('base_version')}->{target}")
        self.store.audit("change_live",
                         {"version": target, "previous": change.get("base_version"),
                          "seq": seq, "parsed_changes": parsed},
                         order_id=order_id, product_id=product_id)

    # ---------- webhooks / retries ----------
    def enqueue_relay_webhook(self, item: dict[str, Any]) -> dict[str, Any]:
        event, wid = extract_event_from_relay_item(item)
        if not wid:
            wid = str(item.get("message_id") or item.get("id") or f"relay-{utc_now_iso()}")
        etype = str(event.get("type") or "unknown")
        lkey = logical_event_key(event)
        new = self.store.record_webhook(wid, etype, lkey, event)
        if new:
            self._wake.set()
        return {"received": True, "duplicate": not new, "webhook_id": wid, "type": etype}

    def accept_webhook(self, webhook_id: str, event: dict[str, Any]) -> dict[str, Any]:
        etype = str(event.get("type") or "unknown")
        lkey = logical_event_key(event)
        new = self.store.record_webhook(webhook_id, etype, lkey, event)
        if new:
            self._wake.set()
        return {"received": True, "duplicate": not new, "webhook_id": webhook_id, "type": etype}

    def process_webhooks_once(self) -> int:
        processed = 0
        for row in self.store.pending_webhooks():
            wid = row["webhook_id"]
            try:
                event = json.loads(row["body_json"])
                res = self.desk.process_webhook(event, wid)
                if isinstance(res, dict) and res.get("defer"):
                    if int(row.get("attempts") or 0) < 20:
                        self.store.mark_webhook(wid, False, res, "deferred waiting for approval record")
                        continue
                    # Keep the row and its event for reconciliation, but stop retrying
                    # and record explicitly that the decision was not resolved.
                    unresolved = {**res, "unresolved": True}
                    self.store.mark_webhook(wid, True, unresolved, "unresolved after retry limit")
                    self.store.audit("approval_event_unresolved",
                                     {"webhook_id": wid, "approval_id": res.get("approval_id"),
                                      "reason": res.get("reason") or res.get("ignored")})
                    processed += 1
                    continue
                self.store.mark_webhook(wid, True, res)
                processed += 1
            except Exception as e:
                # Leave pending for retry; no side effects are duplicated thanks to idempotency keys.
                self.store.mark_webhook(wid, False, None, str(e)[:500])
        return processed

    def retry_pending_tasks_once(self) -> int:
        return self.desk.retry_pending_tasks()

    def start_workers(self) -> None:
        if self._threads:
            return
        def webhook_loop() -> None:
            while not self._stop.is_set():
                try:
                    self.process_webhooks_once()
                except Exception:
                    pass
                self._wake.wait(0.5)
                self._wake.clear()
        def retry_loop() -> None:
            while not self._stop.is_set():
                try:
                    self.retry_pending_tasks_once()
                except Exception:
                    pass
                self._stop.wait(2.0)
        for target, name in ((webhook_loop, "harness-webhooks"), (retry_loop, "harness-retries")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            try:
                t.join(timeout=2.0)
            except Exception:
                pass
        try:
            self._pool.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
