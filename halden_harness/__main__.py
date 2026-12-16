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


def build_app(settings):
    store = Store(settings.db_path)
    orch = Orchestrator(store, settings.artifacts_dir)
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
        }))
        return 0 if not missing else 2

    store, orch, contract = build_app(settings)
    print(f"[harness] contract_version=1 db={settings.db_path} artifacts={settings.artifacts_dir}")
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
