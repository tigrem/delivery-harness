from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from halden_harness.__main__ import main
from halden_harness.config import load_settings
from halden_harness.http_server import HarnessHttpServer

ROOT = Path(__file__).resolve().parents[1]


def _env(**values: str):
    """Isolate tests from any developer .env file and unrelated environment."""
    base = {"HARNESS_ENV_FILE": str(ROOT / "tests" / "nonexistent-test.env")}
    base.update(values)
    return patch.dict(os.environ, base, clear=True)


class ConfigTests(unittest.TestCase):
    def test_port_takes_precedence_over_harness_port(self):
        with _env(PORT="9123", HARNESS_PORT="8123"):
            self.assertEqual(load_settings().port, 9123)

    def test_harness_port_used_when_port_absent(self):
        with _env(HARNESS_PORT="8123"):
            self.assertEqual(load_settings().port, 8123)

    def test_default_port(self):
        with _env():
            self.assertEqual(load_settings().port, 8765)

    def test_port_binds_all_interfaces(self):
        with _env(PORT="9123"):
            self.assertEqual(load_settings().host, "0.0.0.0")

    def test_local_default_stays_on_loopback(self):
        with _env():
            self.assertEqual(load_settings().host, "127.0.0.1")

    def test_explicit_host_wins_over_port_default(self):
        with _env(PORT="9123", HARNESS_HOST="127.0.0.1"):
            self.assertEqual(load_settings().host, "127.0.0.1")

    def test_relay_settings_are_preserved(self):
        with _env(SIMHOURS_RELAY_URL="https://simhours.example/api/mcp/relay",
                  SIMHOURS_RELAY_KEY="swrelay.v1.test"):
            s = load_settings()
        self.assertEqual(s.relay_url, "https://simhours.example/api/mcp/relay")
        self.assertEqual(s.relay_key, "swrelay.v1.test")
        self.assertEqual(s.host, "127.0.0.1")
        self.assertEqual(s.port, 8765)

    def test_sandbox_settings_are_loaded(self):
        with _env(
            SIMHOURS_MODEL_OPENAI_BASE_URL="https://models.example/v1",
            SIMHOURS_MODEL_ANTHROPIC_BASE_URL="https://models.example",
            SIMHOURS_MODEL_API_KEY="model-secret-value",
            SIMHOURS_BUDGET_USD="12.50",
            SIMHOURS_GIT_REMOTE="ssh://git@example.invalid/products",
            SIMHOURS_WORKDIR="/tmp/simhours-work",
        ):
            s = load_settings()
        self.assertEqual(s.model_openai_base_url, "https://models.example/v1")
        self.assertEqual(s.model_anthropic_base_url, "https://models.example")
        self.assertEqual(s.model_api_key, "model-secret-value")
        self.assertEqual(s.budget_usd, Decimal("12.50"))
        self.assertEqual(s.git_remote, "ssh://git@example.invalid/products")
        self.assertEqual(s.workdir, Path("/tmp/simhours-work"))
        self.assertTrue(s.model_configured)
        self.assertEqual(s.config_errors, ())

    def test_secrets_are_not_in_repr(self):
        with _env(SIMHOURS_RELAY_KEY="relay-secret-value",
                  SIMHOURS_MODEL_API_KEY="model-secret-value",
                  SIMHOURS_GIT_REMOTE="https://user:git-secret@example.invalid/repo"):
            text = repr(load_settings())
        for secret in ("relay-secret-value", "model-secret-value", "git-secret"):
            self.assertNotIn(secret, text)

    def test_invalid_values_are_reported_without_echoing_secrets(self):
        with _env(PORT="not-a-port", SIMHOURS_BUDGET_USD="lots",
                  SIMHOURS_MODEL_OPENAI_BASE_URL="model-secret-value"):
            s = load_settings()
        self.assertEqual(s.port, 8765)
        self.assertIsNone(s.budget_usd)
        errors = " ".join(s.config_errors)
        self.assertIn("PORT", errors)
        self.assertIn("SIMHOURS_BUDGET_USD", errors)
        self.assertIn("SIMHOURS_MODEL_OPENAI_BASE_URL", errors)
        self.assertNotIn("model-secret-value", errors)

    def test_check_config_reports_booleans_only(self):
        with tempfile.TemporaryDirectory() as tmp, _env(
            SIMHOURS_RELAY_URL="https://simhours.example/api/mcp/relay",
            SIMHOURS_RELAY_KEY="relay-secret-value",
            SIMHOURS_MODEL_OPENAI_BASE_URL="https://models.example/v1",
            SIMHOURS_MODEL_API_KEY="model-secret-value",
            SIMHOURS_BUDGET_USD="5",
            SIMHOURS_GIT_REMOTE="https://user:git-secret@example.invalid/repo",
            SIMHOURS_WORKDIR=tmp,
            HARNESS_DATA_DIR=os.path.join(tmp, "data"),
            HARNESS_ARTIFACTS_DIR=os.path.join(tmp, "artifacts"),
            PORT="9123",
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--check-config"])
        text = out.getvalue()
        data = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(data["missing"], [])
        self.assertEqual(data["host"], "0.0.0.0")
        self.assertEqual(data["port"], 9123)
        self.assertTrue(data["relay_key_configured"])
        self.assertTrue(data["model_api_key_configured"])
        self.assertTrue(data["budget_usd_configured"])
        self.assertTrue(data["git_remote_configured"])
        self.assertTrue(data["workdir_configured"])
        self.assertEqual(data["errors"], [])
        for secret in ("relay-secret-value", "model-secret-value", "git-secret"):
            self.assertNotIn(secret, text)

    def test_check_config_fails_on_invalid_configuration(self):
        with tempfile.TemporaryDirectory() as tmp, _env(
            SIMHOURS_RELAY_URL="https://simhours.example/api/mcp/relay",
            SIMHOURS_RELAY_KEY="swrelay.v1.test",
            PORT="bad-port",
            HARNESS_DATA_DIR=os.path.join(tmp, "data"),
            HARNESS_ARTIFACTS_DIR=os.path.join(tmp, "artifacts"),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--check-config"])
        self.assertEqual(code, 2)
        self.assertTrue(json.loads(out.getvalue())["errors"])

    def test_http_transport_refuses_invalid_configuration(self):
        with tempfile.TemporaryDirectory() as tmp, _env(
            PORT="bad-port",
            HARNESS_DATA_DIR=os.path.join(tmp, "data"),
            HARNESS_ARTIFACTS_DIR=os.path.join(tmp, "artifacts"),
        ):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(["--transport", "https"])
        self.assertEqual(code, 2)
        self.assertIn("invalid configuration", err.getvalue())


class _StubContract:
    def describe(self):
        return {"contract_version": "1", "name": "stub-harness", "version": "1.0.0"}

    def tool_definitions(self):
        return []

    def process_tool(self, name, arguments):
        return {}


class _StubStore:
    def query_all(self, *args, **kwargs):
        return []


class _StubOrchestrator:
    store = _StubStore()


class HttpServerTests(unittest.TestCase):
    def test_health_endpoint_and_container_binding(self):
        server = HarnessHttpServer("0.0.0.0", 0, _StubContract(), _StubOrchestrator())
        server.start_background()
        try:
            self.assertEqual(server._httpd.server_address[0], "0.0.0.0")
            port = server.port_actual
            for path in ("/health", "/healthz"):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                    body = json.loads(resp.read())
                    self.assertEqual(resp.status, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["contract_version"], "1")
        finally:
            server.stop()


class ContainerFilesTests(unittest.TestCase):
    def test_dockerfile_targets_amd64_non_root_and_health_endpoint(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--platform=linux/amd64", text)
        self.assertIn("USER app", text)
        self.assertIn("HEALTHCHECK", text)
        self.assertIn("/health", text)
        self.assertIn('"--transport", "https"', text)

    def test_dockerignore_excludes_secrets_and_runtime_state(self):
        entries = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        for entry in (".env", "data/", "artifacts/", ".git/"):
            self.assertIn(entry, entries)


if __name__ == "__main__":
    unittest.main()
