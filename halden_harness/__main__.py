from __future__ import annotations

import argparse
import json
import signal
import sys
import time

from .config import load_settings
from .contract import FactoryContract
from .http_server import HarnessHttpServer
from .orchestrator import Orchestrator
from .relay import RelayClient, RelayRunner, RelayError
from .store import Store
from .util import redact


def build_app(settings, *, diagnostic: bool = False):
    if diagnostic:
        # Keep diagnostic writes out of the business database and artifacts.
        db_path = settings.data_dir / "diagnostic.sqlite3"
        artifacts_dir = settings.artifacts_dir / "diagnostic"
    else:
        db_path = settings.db_path
        artifacts_dir = settings.artifacts_dir
    store = Store(db_path, diagnostic=diagnostic)
    orch = Orchestrator(store, artifacts_dir, diagnostic=diagnostic,
                        product_repos_dir=settings.workdir,
                        product_git_remote=settings.git_remote)
    contract = FactoryContract(store, orch)
    return store, orch, contract


def resume_orders(store: Store, orch: Orchestrator) -> int:
    rows = store.query_all(
        "SELECT order_id, kind FROM orders WHERE state IN ('queued','discovering','building','testing','deploying') ORDER BY created_at"
    )
    seen = {row["order_id"] for row in rows}
    # A change order may be mid-reconciliation even if its order row is not in a
    # resumable state (for example after a crash between activation and finalize).
    extra_changes = [r for r in store.pending_change_orders() if r["order_id"] not in seen]
    for row in rows:
        if row["kind"] == "new_product":
            orch.start_new_order(row["order_id"])
        else:
            orch.start_change_order(row["order_id"])
    for change in extra_changes:
        orch.start_change_order(change["order_id"])
    return len(rows) + len(extra_changes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verified Delivery Harness (Factory contract v1, Halden Trail)")
    parser.add_argument("--transport", choices=["relay", "https"], default="relay",
                        help="relay (default, connects out to Sim Hours) or https (local MCP/webhook server)")
    parser.add_argument("--check-config", action="store_true", help="validate configuration and exit")
    parser.add_argument("--review", choices=["list", "show", "approve", "reject"],
                        help="operator review of a held client change")
    parser.add_argument("--order", default="", help="change order id for --review show/approve/reject")
    parser.add_argument("--reviewer", default="", help="reviewer name recorded on approve/reject")
    parser.add_argument("--reason", default="", help="review note recorded on approve/reject")
    parser.add_argument("--rules", default=None,
                        help="comma-separated rule ids to approve individually")
    parser.add_argument("--diagnostic", action="store_true",
                        help="read-only mode: only allowlisted world tools; no mutations")
    args = parser.parse_args(argv)
    settings = load_settings()

    if args.check_config:
        missing = []
        if args.transport == "relay":
            if not settings.relay_url:
                missing.append("SIMHOURS_RELAY_URL")
            if not settings.relay_key:
                missing.append("SIMHOURS_RELAY_KEY")
        print(json.dumps({
            "transport": args.transport,
            "relay_url_configured": bool(settings.relay_url),
            "relay_key_configured": bool(settings.relay_key),
            "missing": missing,
            "db_path": str(settings.db_path),
            "artifacts_dir": str(settings.artifacts_dir),
            "host": settings.host,
            "port": settings.port,
            # Booleans only: never echo keys, tokens, URLs or remotes.
            "model_openai_base_url_configured": bool(settings.model_openai_base_url),
            "model_anthropic_base_url_configured": bool(settings.model_anthropic_base_url),
            "model_api_key_configured": bool(settings.model_api_key),
            "budget_usd_configured": settings.budget_usd is not None,
            "git_remote_configured": bool(settings.git_remote),
            "workdir_configured": settings.workdir is not None,
            "diagnostic": args.diagnostic,
            "errors": list(settings.config_errors),
        }))
        return 0 if not missing and not settings.config_errors else 2

    if args.diagnostic and args.review in ("approve", "reject"):
        print(json.dumps({"error": "diagnostic mode cannot approve, reject or activate client rules"}))
        return 2

    if args.review:
        from .review import run_review_command
        rule_ids = None
        if args.rules is not None:
            parts = args.rules.split(",")
            if not args.rules.strip() or any(not part.strip() for part in parts):
                print(json.dumps({
                    "error": "--rules must contain comma-separated, non-empty rule IDs"
                }))
                return 2
            rule_ids = [part.strip() for part in parts]

        return run_review_command(args.review, store=Store(settings.db_path),
                                  order_id=args.order, reviewer=args.reviewer,
                                  reason=args.reason, product_root=settings.workdir,
                                  product_remote=settings.git_remote,
                                  rule_ids=rule_ids)

    if settings.config_errors:
        for error in settings.config_errors:
            print(f"[harness] configuration warning: {error}", file=sys.stderr)
        if args.transport == "https":
            print("[harness] refusing to start the HTTP front door with invalid configuration",
                  file=sys.stderr)
            return 2

    store, orch, contract = build_app(settings, diagnostic=args.diagnostic)
    print(f"[harness] contract_version=1 db={settings.db_path} artifacts={settings.artifacts_dir}")
    if args.diagnostic:
        print("[harness] DIAGNOSTIC mode: world mutations are blocked; only read-only tools are allowed")
    resumed = resume_orders(store, orch)
    if resumed:
        print(f"[harness] resumed {resumed} unfinished order(s)")

    if args.transport == "https":
        server = HarnessHttpServer(settings.host, settings.port, contract, orch)
        print(f"[harness] HTTPS/HTTP mode listening on http://{settings.host}:{settings.port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("[harness] stopping")
        finally:
            server.stop()
            orch.stop()
        return 0

    if not settings.relay_url or not settings.relay_key:
        print("[harness] missing SIMHOURS_RELAY_URL or SIMHOURS_RELAY_KEY; copy .env.example to .env and fill it in.",
              file=sys.stderr)
        orch.stop()
        return 2

    relay = RelayClient(settings.relay_url, settings.relay_key)
    runner = RelayRunner(relay, contract, orch, wait_s=settings.poll_wait_s, max_workers=settings.max_workers)

    def _stop(signum=None, frame=None):
        runner.stop()
        orch.stop()
        relay.close()

    try:
        signal.signal(signal.SIGINT, _stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _stop)
    except Exception:
        pass

    try:
        # Verify relay connectivity/auth and tool availability before starting the loop.
        tools = relay.tools()
        required = {"endpoint_inbox_next", "endpoint_inbox_ack", "endpoint_reply"}
        missing = sorted(required - set(tools.keys()))
        if missing:
            print(f"[harness] relay is missing required tools: {missing}", file=sys.stderr)
            relay.close()
            orch.stop()
            return 3
        print(f"[harness] connected to relay; tools available: {len(tools)}; polling inbox")
        runner.run_forever()
    except RelayError as e:
        print(f"[harness] relay error: {redact(str(e), [settings.relay_key])}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        _stop()
    finally:
        relay.close()
        orch.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
