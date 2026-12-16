from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx

from .util import json_dumps, redact, retry_backoff, sleep


def json_safe(value: Any) -> Any:
    """Convert Python values (Decimal/date/set) into JSON-compatible values."""
    if isinstance(value, Decimal):
        # World schemas describe money as numbers; keep Decimal math internal.
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, set):
        return [json_safe(v) for v in sorted(value)]
    return value


class McpError(RuntimeError):
    pass


class McpAuthError(McpError):
    pass


class McpTransientError(McpError):
    pass


class McpToolError(McpError):
    pass


@dataclass
class ToolCallResult:
    raw: dict[str, Any]
    is_error: bool
    payload: Any
    text: str


def parse_tool_result(raw: dict[str, Any]) -> ToolCallResult:
    """Extract structured/text content from an MCP tools/call result."""
    if not isinstance(raw, dict):
        return ToolCallResult({}, False, raw, str(raw))
    is_error = bool(raw.get("isError"))
    structured = raw.get("structuredContent")
    content = raw.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    texts.append(item["text"])
                elif item.get("type") == "resource" and isinstance(item.get("resource"), dict):
                    t = item["resource"].get("text")
                    if isinstance(t, str):
                        texts.append(t)
    text = "\n".join(texts)
    payload: Any = None
    if structured is not None:
        payload = structured
    elif texts:
        joined = text.strip()
        parsed = None
        try:
            parsed = json.loads(joined)
        except Exception:
            parsed = None
        if parsed is not None:
            payload = parsed
        else:
            # Some servers return multiple JSON lines or a JSON object prefix.
            lines = [ln.strip() for ln in joined.splitlines() if ln.strip()]
            objs = []
            for ln in lines:
                try:
                    objs.append(json.loads(ln))
                except Exception:
                    objs = []
                    break
            if len(objs) == 1:
                payload = objs[0]
            elif len(objs) > 1:
                payload = objs
            else:
                payload = joined
    elif "result" in raw:
        payload = raw["result"]
        text = str(payload)
    return ToolCallResult(raw, is_error, payload, text)


class McpHttpClient:
    """Minimal MCP Streamable HTTP client (JSON or SSE responses)."""

    def __init__(self, url: str, token: str = "", *, timeout: float = 30.0, protocol_version: str = "2025-03-26"):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.protocol_version = protocol_version
        self._client = httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=True)
        self._id = 0
        self._id_lock = threading.Lock()
        self._session_lock = threading.RLock()
        self._session_id: str | None = None
        self._initialized = False

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        if self._initialized:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    def _next_id(self) -> int:
        with self._id_lock:
            self._id += 1
            return self._id

    def _post(self, payload: dict[str, Any], *, timeout: float | None = None) -> httpx.Response:
        try:
            return self._client.post(self.url, headers=self._headers(), json=json_safe(payload),
                                     timeout=timeout or self.timeout)
        except httpx.TimeoutException as e:
            raise McpTransientError(f"timeout calling MCP server: {e}") from e
        except httpx.HTTPError as e:
            raise McpTransientError(f"network error calling MCP server: {e}") from e

    def _parse_response(self, resp: httpx.Response, expected_id: int | None = None) -> dict[str, Any] | None:
        if resp.status_code in (401, 403):
            raise McpAuthError(f"MCP authorization failed (HTTP {resp.status_code})")
        if resp.status_code in (429, 500, 502, 503, 504):
            raise McpTransientError(f"MCP server HTTP {resp.status_code}")
        if resp.status_code >= 400:
            body = redact(resp.text[:500], [self.token])
            raise McpError(f"MCP HTTP {resp.status_code}: {body}")
        ctype = (resp.headers.get("content-type") or "").lower()
        if resp.status_code == 202 or not resp.content:
            return None
        if "text/event-stream" in ctype:
            messages: list[dict[str, Any]] = []
            data_lines: list[str] = []
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif line.strip() == "" and data_lines:
                    raw = "\n".join(data_lines)
                    data_lines = []
                    try:
                        messages.append(json.loads(raw))
                    except Exception:
                        pass
            if data_lines:
                try:
                    messages.append(json.loads("\n".join(data_lines)))
                except Exception:
                    pass
            if expected_id is not None:
                for m in messages:
                    if isinstance(m, dict) and m.get("id") == expected_id:
                        return m
            for m in messages:
                if isinstance(m, dict) and ("result" in m or "error" in m):
                    return m
            return messages[-1] if messages else None
        try:
            obj = resp.json()
        except Exception as e:
            raise McpError(f"Invalid JSON from MCP server: {redact(resp.text[:300], [self.token])}") from e
        if isinstance(obj, list):
            if expected_id is not None:
                for m in obj:
                    if isinstance(m, dict) and m.get("id") == expected_id:
                        return m
            return obj[-1] if obj else None
        return obj if isinstance(obj, dict) else None

    def _request(self, method: str, params: dict[str, Any] | None = None, *,
                 notification: bool = False, timeout: float | None = None,
                 retry_transient: bool = True, max_attempts: int = 4) -> Any:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        req_id: int | None = None
        if not notification:
            req_id = self._next_id()
            payload["id"] = req_id
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = self._post(payload, timeout=timeout)
                msg = self._parse_response(resp, req_id)
                if notification:
                    return None
                if msg is None:
                    raise McpTransientError("Empty MCP response")
                if "error" in msg:
                    err = msg["error"]
                    raise McpError(f"MCP error {err.get('code')}: {err.get('message')}")
                return msg.get("result")
            except (McpTransientError, httpx.HTTPError) as e:
                if not retry_transient or attempt >= max_attempts:
                    raise
                sleep(retry_backoff(attempt))

    def initialize(self, force: bool = False) -> None:
        with self._session_lock:
            if self._initialized and not force:
                return
            if force:
                self._session_id = None
                self._initialized = False
            last_err: Exception | None = None
            for attempt in range(1, 5):
                try:
                    payload = {
                        "jsonrpc": "2.0", "id": self._next_id(), "method": "initialize",
                        "params": {
                            "protocolVersion": self.protocol_version,
                            "capabilities": {},
                            "clientInfo": {"name": "delivery-harness-halden", "version": "1.0.0"},
                        },
                    }
                    resp = self._post(payload)
                    if resp.status_code in (401, 403):
                        raise McpAuthError(f"MCP authorization failed (HTTP {resp.status_code})")
                    if resp.status_code >= 500 or resp.status_code == 429:
                        raise McpTransientError(f"MCP initialize HTTP {resp.status_code}")
                    sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                    if sid:
                        self._session_id = sid
                    msg = self._parse_response(resp, payload["id"])
                    if msg and "error" in msg:
                        err = msg["error"]
                        raise McpError(f"MCP initialize error {err.get('code')}: {err.get('message')}")
                    # initialize notification
                    self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    self._initialized = True
                    return
                except (McpTransientError, httpx.HTTPError) as e:
                    last_err = e
                    if attempt < 4:
                        sleep(retry_backoff(attempt))
            raise last_err or McpTransientError("MCP initialize failed")

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            try:
                res = self._request("tools/list", params)
            except McpError as e:
                if "session" in str(e).lower() or "400" in str(e):
                    self.initialize(force=True)
                    res = self._request("tools/list", params)
                else:
                    raise
            if not isinstance(res, dict):
                break
            batch = res.get("tools") or []
            if isinstance(batch, list):
                tools.extend(t for t in batch if isinstance(t, dict))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool_raw(self, name: str, arguments: dict[str, Any] | None = None, *,
                      timeout: float | None = None, retry_transient: bool = True,
                      max_attempts: int = 4) -> dict[str, Any]:
        self.initialize()
        params = {"name": name, "arguments": arguments or {}}
        try:
            res = self._request("tools/call", params, timeout=timeout,
                                retry_transient=retry_transient, max_attempts=max_attempts)
        except McpError as e:
            msg = str(e).lower()
            if "session" in msg or "http 404" in msg or "http 400" in msg:
                self.initialize(force=True)
                res = self._request("tools/call", params, timeout=timeout,
                                    retry_transient=retry_transient, max_attempts=max_attempts)
            else:
                raise
        if not isinstance(res, dict):
            raise McpError(f"Unexpected tools/call result for {name}: {res!r}")
        return res

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *,
                  timeout: float | None = None, retry_transient: bool = True,
                  max_attempts: int = 4) -> ToolCallResult:
        raw = self.call_tool_raw(name, arguments, timeout=timeout, retry_transient=retry_transient,
                                 max_attempts=max_attempts)
        return parse_tool_result(raw)
