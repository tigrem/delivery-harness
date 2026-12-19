from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from halden_harness.contract import FactoryContract
from halden_harness.orchestrator import Orchestrator
from halden_harness.relay import RelayClient, RelayRunner
from halden_harness.store import Store

from .mock_services import MockRelayServer, MockRelayState, MockWorldServer, MockWorldState


class _RecordingProvider:
    """Test-only provider: records the release sequence without pushing anywhere."""

    def __init__(self):
        self.calls = []

    def ensure_repository(self, repo):
        self.calls.append(("ensure_repository", repo.url))

    def create_issue(self, repo, *, title, body):
        self.calls.append(("create_issue", title))
        return "https://issues.example.invalid/harness/1"

    def publish(self, repo, commit, required_files):
        self.calls.append(("publish", commit))
        return ""


class HarnessFixture:
    def __init__(self, world_state: MockWorldState | None = None, reply_output_type: str = "object"):
        self.world_state = world_state or MockWorldState()
        self.world_server = MockWorldServer(self.world_state)
        self.relay_state = MockRelayState(reply_output_type=reply_output_type)
        self.relay_server = MockRelayServer(self.relay_state)
        self.tmpdir = Path(tempfile.mkdtemp(prefix="halden-test-"))
        self.data_dir = self.tmpdir / "data"
        self.artifacts_dir = self.tmpdir / "artifacts"
        self._started = False

    def start(self) -> "HarnessFixture":
        self.world_server.start()
        self.relay_server.start()
        self.store, self.orch, self.contract, self.relay, self.runner = self._build_stack()
        self._started = True
        return self

    def _build_stack(self):
        store = Store(self.data_dir / "harness.sqlite3")
        self.provider = _RecordingProvider()
        orch = Orchestrator(store, self.artifacts_dir, product_repos_dir=self.tmpdir / "products",
                            product_git_remote="https://products.example.invalid/harness",
                            product_provider=self.provider)
        contract = FactoryContract(store, orch)
        relay = RelayClient(self.relay_server.url, "swrelay.v1.test-key")
        runner = RelayRunner(relay, contract, orch, wait_s=0, max_workers=4)
        orch.start_workers()
        return store, orch, contract, relay, runner

    def restart_core(self) -> None:
        """Simulate a process restart keeping the same persistent DB and artifacts."""
        try:
            self.orch.stop()
        except Exception:
            pass
        try:
            self.relay.close()
        except Exception:
            pass
        self.store, self.orch, self.contract, self.relay, self.runner = self._build_stack()

    def stop(self) -> None:
        try:
            if hasattr(self, "runner"):
                self.runner.stop()
        except Exception:
            pass
        try:
            if hasattr(self, "orch"):
                self.orch.stop()
        except Exception:
            pass
        try:
            if hasattr(self, "relay"):
                self.relay.close()
        except Exception:
            pass
        try:
            self.world_server.stop()
        except Exception:
            pass
        try:
            self.relay_server.stop()
        except Exception:
            pass
        try:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
        except Exception:
            pass

    def pump_reply(self, message_id: str, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if message_id in self.relay_state.replies:
                return dict(self.relay_state.replies[message_id])
            self.runner.run_once(wait_s=0)
            time.sleep(0.01)
        raise TimeoutError(f"no reply for {message_id}")

    def call(self, tool: str, arguments: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        mid = self.relay_state.enqueue_call(tool, arguments)
        rep = self.pump_reply(mid, timeout=timeout)
        if rep.get("error"):
            return {"_error": rep["error"]}
        return rep.get("output")

    def drain(self, seconds: float = 0.2) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.runner.run_once(wait_s=0)
            time.sleep(0.01)

    def wait_order(self, order_id: str, state: str = "live", timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.store.get_order(order_id)
            if last and last.get("state") == state:
                return last
            time.sleep(0.02)
        raise TimeoutError(f"order {order_id} not {state}: {last}")

    def wait_until(self, predicate: Callable[[], bool], timeout: float = 10.0, message: str = "") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            self.runner.run_once(wait_s=0)
            time.sleep(0.02)
        raise TimeoutError(message or "condition not met")

    def authorize_policy(self, product_id: str, *, threshold: str = "250") -> None:
        """Explicitly establish a trusted approval threshold for a test product.

        Mirrors an operator/contract fixture configuring the client's policy,
        instead of relying on the engine's default being treated as client rules.
        """
        row = self.store.active_policy(product_id)
        record = json.loads(row["config_json"])
        record["approval_threshold"] = threshold
        record["approval_threshold_source"] = "client"
        self.store.execute(
            "UPDATE policies SET config_json=? WHERE product_id=? AND version=?",
            (json.dumps(record), product_id, row["version"]),
        )

    @property
    def world_config(self) -> dict[str, Any]:
        return {
            "mcp_url": self.world_server.url,
            "factory_token": "factory-token-test",
            "app_token": "app-token-test",
            "webhook_secret": "whsec_dGVzdHNlY3JldA==",
            "inbound_url": self.relay_server.url + "/inbound",
            "inbound_secret": "whsec_aW5ib3VuZHNlY3JldA==",
            "expires_at": "2026-12-15T00:00:00Z",
        }

    def submit_new_halden(self, order_id: str = "order-halden-1", run_id: str = "run-1",
                          virtual_now: str = "2026-12-14T09:00:00Z",
                          request_text: str = "We sell outdoor gear online and get about 400 return and refund requests a week. Build refund software following our returns policy, escalate the odd ones, and ask before refunds over our approval limit.") -> dict[str, Any]:
        return self.call("submit_order", {
            "order_id": order_id, "run_id": run_id, "kind": "new_product",
            "client_name": "Halden Trail", "request_text": request_text,
            "world": self.world_config, "virtual_now": virtual_now,
        })

    def add_ticket(self, ticket_id: str, email: str, order_id: str, body: str,
                   subject: str = "Return request", order_number: str | None = None) -> None:
        self.world_state.add_ticket({
            "ticket_id": ticket_id, "customer_email": email, "order_number": order_number or "",
            "subject": subject, "body": body, "body_text": body,
        })

    def deliver_ticket(self, request_id: str, ticket_id: str, product_id: str = "order-halden-1",
                       virtual_now: str = "2026-12-14T12:00:00Z",
                       payload: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        if payload is None:
            payload = {"ticket": {"ticket_id": ticket_id}}
        return self.call("deliver", {
            "product_id": product_id, "request_id": request_id, "kind": "ticket.created",
            "virtual_now": virtual_now, "payload": payload,
        }, timeout=timeout)
