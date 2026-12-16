from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .contract import ContractValidationError, FactoryContract
from .mcp_client import McpAuthError, McpError, McpHttpClient, parse_tool_result
from .orchestrator import Orchestrator
from .util import json_dumps, redact, sleep


class RelayError(RuntimeError):
    pass


class RelayAuthError(RelayError):
    """Fatal relay authentication/authorization failure."""
    pass


def _shape_summary(value: Any) -> str:
    """Describe a payload's shape without echoing values (which may be secret)."""
    if isinstance(value, dict):
        keys = sorted(str(k) for k in value)
        shown = keys[:12]
        suffix = "" if len(keys) <= 12 else f",...({len(keys)} keys)"
        return f"object keys={shown}{suffix}"
    if isinstance(value, list):
        types = sorted({type(v).__name__ for v in value[:5]})
        return f"array len={len(value)} item_types={types}"
    if isinstance(value, str):
        return f"string len={len(value)}"
    return type(value).__name__


def _empty_inbox_dict(value: dict[str, Any]) -> bool:
    for v in value.values():
        if v is None or v is False or v == "" or v == [] or v == {}:
            continue
        return False
    return True


def _parse_inbox_payload(payload: Any, depth: int = 0) -> dict[str, Any] | None:
    """Parse one endpoint_inbox_next response.

    Empty envelopes mean "no work". A non-empty response we cannot recognise is
    an error, not an empty inbox, so it is surfaced instead of silently dropped.
    """
    if payload is None or payload == "" or payload == {} or payload == []:
        return None
    if depth > 3:
        raise RelayError(f"unrecognised endpoint_inbox_next response: {_shape_summary(payload)}")
    item = payload
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            raise RelayError(
                f"unrecognised endpoint_inbox_next response: {_shape_summary(payload)}"
            ) from None
        return _parse_inbox_payload(parsed, depth + 1)
    if isinstance(item, list):
        if not item:
            return None
        item = item[0]
    if isinstance(item, dict):
        if "item" in item:
            if item["item"] is None:
                return None
            item = item["item"]
        elif isinstance(item.get("messages"), list):
            if not item["messages"]:
                return None
            item = item["messages"][0]
        elif isinstance(item.get("items"), list):
            if not item["items"]:
                return None
            item = item["items"][0]
        elif isinstance(item.get("message"), dict):
            item = item["message"]
        elif isinstance(item.get("data"), dict) and (
                item["data"].get("kind") or item["data"].get("message_id")):
            item = item["data"]
    if not isinstance(item, dict):
        raise RelayError(f"unrecognised endpoint_inbox_next response: {_shape_summary(payload)}")
    if not (item.get("message_id") or item.get("messageId") or item.get("id")):
        if not (item.get("kind") or item.get("type")):
            if _empty_inbox_dict(item):
                return None
            raise RelayError(
                f"unrecognised endpoint_inbox_next response: {_shape_summary(item)}"
            )
    return item


def _is_network_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return any(h in msg for h in (
        "network", "getaddrinfo", "name resolution", "name or service not known",
        "temporary failure", "dns", "connection", "timed out", "timeout",
        "unreachable", "11001", "10054", "10060",
    ))


class RelayClient:
    """Client for the Sim Hours Relay MCP server (/api/mcp/relay)."""

    def __init__(self, url: str, key: str, *, timeout: float = 40.0):
        self.url = url
        self.key = key
        self._mcp = McpHttpClient(url, key, timeout=timeout)
        self._tools: dict[str, dict[str, Any]] | None = None
        self._lock = threading.RLock()

    def close(self) -> None:
        self._mcp.close()

    def tools(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            if self._tools is None:
                try:
                    listed = self._mcp.list_tools()
                except McpAuthError as e:
                    raise RelayAuthError(redact(str(e), [self.key])) from e
                except McpError as e:
                    raise RelayError(redact(str(e), [self.key])) from e
                self._tools = {str(t.get("name")): t for t in listed if t.get("name")}
            return self._tools

    def _schema(self, name: str) -> dict[str, Any]:
        t = self.tools().get(name) or {}
        s = t.get("inputSchema")
        return s if isinstance(s, dict) else {}

    def _build_args(self, name: str, canonical: dict[str, Any]) -> dict[str, Any]:
        schema = self._schema(name)
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        if not props:
            return {k: v for k, v in canonical.items() if v is not None}
        out: dict[str, Any] = {}
        norm_props = {p.lower().replace("_", "").replace("-", ""): p for p in props}
        for k, v in canonical.items():
            if v is None:
                continue
            nk = k.lower().replace("_", "").replace("-", "")
            p = norm_props.get(nk)
            if p is None:
                aliases = {
                    "waits": ["waits", "waitseconds", "waittimeout", "timeoutseconds"],
                    "messageid": ["messageid", "id", "message"],
                }
                for alt in aliases.get(nk, []):
                    if alt in norm_props:
                        p = norm_props[alt]
                        break
            if p is not None:
                out[p] = v
        return out

    def _call_raw(self, name: str, canonical: dict[str, Any], *, timeout: float | None = None
                  ) -> Any:
        if name not in self.tools():
            raise RelayError(f"relay server does not expose required tool {name}")
        args = self._build_args(name, canonical)
        try:
            res = self._mcp.call_tool(name, args, timeout=timeout, retry_transient=True, max_attempts=4)
        except McpAuthError as e:
            raise RelayAuthError(redact(str(e), [self.key])) from e
        except McpError as e:
            raise RelayError(redact(str(e), [self.key])) from e
        if res.is_error:
            msg = redact(res.text or json_dumps(res.payload), [self.key])
            raise RelayError(f"{name} failed: {msg}")
        return res.payload

    def inbox_next(self, wait_s: int = 20) -> dict[str, Any] | None:
        wait_s = max(0, min(25, int(wait_s)))
        payload = self._call_raw("endpoint_inbox_next", {"wait_s": wait_s}, timeout=max(35.0, wait_s + 15))
        return _parse_inbox_payload(payload)

    def ack(self, message_id: str) -> Any:
        return self._call_raw("endpoint_inbox_ack", {"message_id": message_id})

    def reply(self, message_id: str, output: Any = None, error: str | None = None) -> Any:
        schema = self._schema("endpoint_reply")
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        if error is not None:
            err = str(error)
            if len(err.encode("utf-8")) > 60 * 1024:
                err = err[:50000] + "...truncated"
            norm_props = {str(p).lower().replace("_", "").replace("-", ""): p for p in props}
            if "error" in norm_props:
                try:
                    return self._call_raw("endpoint_reply", {"message_id": message_id, "error": err})
                except RelayError:
                    pass
            if "output" in norm_props:
                out_schema = props.get(norm_props["output"])
                out_type = out_schema.get("type") if isinstance(out_schema, dict) else None
                val = json_dumps({"error": err}) if out_type == "string" else {"error": err}
                return self._call_raw("endpoint_reply", {"message_id": message_id, "output": val})
            return self._call_raw("endpoint_reply", {"message_id": message_id, "error": err})
        # output path: adapt to the schema's expected output type.
        out_schema = props.get("output") if isinstance(props, dict) else None
        typ = out_schema.get("type") if isinstance(out_schema, dict) else None
        desc = str((out_schema or {}).get("description") or "").lower() if isinstance(out_schema, dict) else ""
        if typ == "string" or (isinstance(typ, list) and typ == ["string"]) or "string" in desc or "json string" in desc:
            val: Any = json_dumps(output)
        else:
            val = output if output is not None else {}
        encoded = json_dumps(val)
        if len(encoded.encode("utf-8")) > 64 * 1024:
            return self.reply(message_id, error="output exceeds 64 KiB limit")
        canonical = {"message_id": message_id, "output": val}
        try:
            return self._call_raw("endpoint_reply", canonical)
        except RelayError as e:
            # Fallback for servers expecting a JSON string when schema was unclear.
            if typ is None and not isinstance(val, str):
                canonical = {"message_id": message_id, "output": json_dumps(val)}
                try:
                    return self._call_raw("endpoint_reply", canonical)
                except RelayError:
                    pass
            raise e

    def run_webhook_send(self, event: dict[str, Any], **extra: Any) -> Any:
        canonical = {"event": event, "payload": event, "body": event}
        canonical.update(extra)
        return self._call_raw("run_webhook_send", canonical)

    def send_inbound(self, event: dict[str, Any], *, webhook_url: str | None = None,
                     webhook_id: str | None = None) -> Any:
        extra: dict[str, Any] = {}
        if webhook_url:
            extra["webhook_url"] = webhook_url
            extra["url"] = webhook_url
        if webhook_id:
            extra["webhook_id"] = webhook_id
            extra["id"] = webhook_id
        return self.run_webhook_send(event, **extra)


def extract_item_kind_and_call(item: dict[str, Any]) -> tuple[str, str | None, dict[str, Any]]:
    kind = str(item.get("kind") or item.get("type") or "").strip().lower()
    if not kind:
        # Infer from nested payload if needed.
        if any(k in item for k in ("tool", "tool_name", "call", "arguments")):
            kind = "call"
        else:
            kind = "unknown"
    if kind not in ("call", "health", "webhook", "probe"):
        # Sometimes the kind itself is the factory tool name.
        if kind in ("describe", "submit_order", "order_status", "deliver"):
            tool = kind
            args = item.get("arguments") or item.get("args") or item.get("input") or item.get("payload") or {}
            return "call", tool, args if isinstance(args, dict) else {}
    if kind != "call":
        # Health/probe might still carry a describe call.
        return kind, None, {}
    tool = item.get("tool") or item.get("tool_name") or item.get("name")
    args = item.get("arguments") or item.get("args") or item.get("input")
    if tool is None:
        for key in ("call", "request", "payload", "data", "message", "body"):
            c = item.get(key)
            if isinstance(c, dict):
                tool = c.get("tool") or c.get("tool_name") or c.get("name") or c.get("method")
                args = c.get("arguments") or c.get("args") or c.get("input") or c.get("params")
                if tool:
                    break
            elif isinstance(c, str):
                try:
                    parsed = json.loads(c)
                    if isinstance(parsed, dict):
                        tool = parsed.get("tool") or parsed.get("tool_name") or parsed.get("name") or parsed.get("method")
                        args = parsed.get("arguments") or parsed.get("args") or parsed.get("input") or parsed.get("params")
                        if tool:
                            break
                except Exception:
                    pass
        if tool is None and isinstance(item.get("payload"), str):
            try:
                parsed = json.loads(item["payload"])
                if isinstance(parsed, dict):
                    tool = parsed.get("tool") or parsed.get("tool_name") or parsed.get("name")
                    args = parsed.get("arguments") or parsed.get("args") or parsed.get("input")
            except Exception:
                pass
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    return "call", str(tool) if tool else None, args


class RelayRunner:
    """Long-poll loop: inbox_next -> ack -> handle kind -> endpoint_reply."""

    def __init__(self, relay: RelayClient, contract: FactoryContract, orchestrator: Orchestrator,
                 *, wait_s: int = 20, max_workers: int = 8, item_timeout: float = 10.0):
        self.relay = relay
        self.contract = contract
        self.orchestrator = orchestrator
        self.wait_s = wait_s
        self.item_timeout = max(1.0, float(item_timeout))
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="relay-call")
        self._stats = {"received": 0, "replied": 0, "errors": 0}
        self._poll_failures = 0
        self._reply_lock = threading.Lock()
        self._replied: set[str] = set()

    def stop(self) -> None:
        self._stop.set()

    def _reply(self, message_id: str, output: Any = None, error: str | None = None) -> None:
        # A per-item deadline may race with a slow handler; endpoint_reply must be
        # sent at most once per message_id, with the deadline answer winning.
        with self._reply_lock:
            if message_id in self._replied:
                return
            self._replied.add(message_id)
        try:
            self.relay.reply(message_id, output=output, error=error)
            with self._reply_lock:
                self._stats["replied"] += 1
        except Exception as e:
            with self._reply_lock:
                self._replied.discard(message_id)
                self._stats["errors"] += 1
            self.orchestrator.store.audit("relay_reply_failed", {"error": str(e), "message_id": message_id})

    def _timeout_reply(self, item: dict[str, Any], message_id: str) -> None:
        kind, tool, args = extract_item_kind_and_call(item)
        self.orchestrator.store.audit(
            "relay_item_timeout",
            {"message_id": message_id, "kind": kind, "tool": tool, "timeout_s": self.item_timeout},
        )
        if kind == "call" and tool == "deliver" and isinstance(args, dict):
            request_id = str(args.get("request_id") or "")
            product_id = str(args.get("product_id") or "")
            out: dict[str, Any] = {
                "request_id": request_id,
                "status": "deferred",
                "summary": "Request accepted; handling exceeded the relay reply deadline. "
                           "Retry with the same request_id to retrieve the stored result.",
            }
            try:
                row = self.orchestrator.store.active_policy(product_id) if product_id else None
                if row:
                    out["served_by_version"] = str(row.get("version"))
            except Exception:
                pass
            self._reply(message_id, output=out)
            return
        self._reply(
            message_id,
            error=f"{tool or kind or 'item'} handling exceeded the relay reply deadline; safe to retry",
        )

    def _dispatch_item(self, item: dict[str, Any]) -> None:
        message_id = str(item.get("message_id") or item.get("messageId") or item.get("id") or "")
        if not message_id:
            return
        timer = threading.Timer(self.item_timeout, self._timeout_reply, args=(item, message_id))
        timer.daemon = True
        timer.start()
        try:
            self.handle_item(item)
        finally:
            timer.cancel()

    def handle_item(self, item: dict[str, Any]) -> None:
        message_id = str(item.get("message_id") or item.get("messageId") or item.get("id") or "")
        if not message_id:
            return
        kind, tool, args = extract_item_kind_and_call(item)
        try:
            if kind == "call":
                if not tool:
                    self._reply(message_id, error="call item missing tool name")
                    return
                try:
                    out = self.contract.process_tool(tool, args)
                except ContractValidationError as e:
                    # Audit the rejection, never the arguments (they may carry secrets).
                    self.orchestrator.store.audit(
                        "relay_call_rejected",
                        {"tool": str(tool), "error": str(e)[:500]},
                    )
                    self._reply(message_id, error=f"invalid request: {e}")
                    return
                self._reply(message_id, output=out)
                return
            if kind == "health":
                out = {"ok": True, **self.contract.describe()}
                self._reply(message_id, output=out)
                return
            if kind == "probe":
                payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                out: dict[str, Any] = {"ok": True}
                for k, v in payload.items():
                    if k not in ("payload", "kind", "message_id"):
                        out[k] = v
                for k in ("nonce", "challenge", "probe"):
                    if k in item:
                        out[k] = item[k]
                    elif k in payload:
                        out[k] = payload[k]
                # If probe carries a tool call, execute it as a call.
                if tool:
                    try:
                        out["result"] = self.contract.process_tool(tool, args)
                    except Exception as e:
                        out["error"] = str(e)
                self._reply(message_id, output=out)
                return
            if kind == "webhook":
                res = self.orchestrator.enqueue_relay_webhook(item)
                self._reply(message_id, output=res)
                return
            self._reply(message_id, error=f"unsupported item kind: {kind}")
        except Exception as e:
            self.orchestrator.store.audit("relay_item_error", {"kind": kind, "error": str(e),
                                                               "message_id": message_id})
            self._reply(message_id, error=f"internal error: {e}")

    def run_once(self, wait_s: int | None = None) -> bool:
        """Poll one item and process it synchronously (useful for tests)."""
        item = self.relay.inbox_next(self.wait_s if wait_s is None else wait_s)
        if not item:
            return False
        self._stats["received"] += 1
        mid = str(item.get("message_id") or item.get("messageId") or item.get("id") or "")
        if not mid:
            self._audit_item_without_id(item)
            return False
        try:
            self.relay.ack(mid)
        except Exception as e:
            self.orchestrator.store.audit("relay_ack_failed", {"error": str(e), "message_id": mid})
            return False
        self.handle_item(item)
        return True

    def _audit_item_without_id(self, item: dict[str, Any]) -> None:
        # Never log the payload: only routing metadata.
        self.orchestrator.store.audit("relay_item_without_id", {
            "kind": str(item.get("kind") or item.get("type") or ""),
            "tool": str(item.get("tool") or item.get("tool_name") or item.get("name") or ""),
        })

    def run_forever(self) -> None:
        self.orchestrator.start_workers()
        while not self._stop.is_set():
            try:
                item = self.relay.inbox_next(self.wait_s)
            except RelayAuthError:
                # Fatal configuration/auth error: surface clearly, never print key.
                raise
            except McpAuthError as e:
                raise RelayAuthError(f"Relay authentication failed: {e}") from e
            except Exception as e:
                msg = redact(str(e), [self.relay.key])
                self.orchestrator.store.audit("relay_poll_error", {"error": msg})
                self._poll_failures += 1
                if (_is_network_error(e)
                        and (self._poll_failures == 1 or self._poll_failures % 30 == 0)):
                    print(f"[harness] relay poll failed ({self._poll_failures}): {msg}; retrying",
                          file=sys.stderr)
                sleep(1.0)
                continue
            self._poll_failures = 0
            if not item:
                continue
            self._stats["received"] += 1
            mid = str(item.get("message_id") or item.get("messageId") or item.get("id") or "")
            if not mid:
                self._audit_item_without_id(item)
                continue
            try:
                self.relay.ack(mid)
            except Exception as e:
                # Ack failure may be transient; still attempt the idempotent request
                # rather than dropping it, because a later re-offer can arrive too late.
                self.orchestrator.store.audit("relay_ack_failed", {"error": str(e), "message_id": mid})
            # Handle each item without blocking the inbox loop.
            self._pool.submit(self._dispatch_item, item)
