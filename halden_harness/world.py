from __future__ import annotations

import hashlib
import json
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .mcp_client import McpAuthError, McpError, McpHttpClient, McpToolError, McpTransientError
from .util import json_dumps, redact, retry_backoff, sleep


class WorldError(RuntimeError):
    pass


class WorldDiagnosticBlocked(WorldError):
    """A world tool that could change state was blocked in diagnostic mode."""


# Canonical harness tool names that are verified read-only. Anything not listed
# here is denied in diagnostic mode, including unknown tools.
DIAGNOSTIC_READ_ONLY_TOOLS = frozenset({
    "view", "ask_person", "policy_list", "policy_read",
    "helpdesk_get_ticket", "helpdesk_search", "helpdesk_customer_returns",
    "orders_get", "orders_search", "orders_get_subscription",
    "payments_get", "payments_get_order", "payments_find_orders",
    "kitchen_get_cutoffs", "teamchat_get_approval",
})


def _diagnostic_allowed(tool: str) -> bool:
    return tool in DIAGNOSTIC_READ_ONLY_TOOLS


# Actual world tool names (after TOOL_FALLBACKS) that are verified read-only.
DIAGNOSTIC_READ_ONLY_ACTUAL_TOOLS = frozenset({
    "view", "ask_person", "policy_list", "policy_read",
    "helpdesk_get_ticket", "helpdesk_search", "helpdesk_customer_returns",
    "orders_get", "orders_search", "orders_get_subscription",
    "payments_get", "payments_get_order", "payments_find_orders",
    "kitchen_get_cutoffs", "teamchat_get_approval",
})


def _diagnostic_allowed_actual(tool: str) -> bool:
    return tool in DIAGNOSTIC_READ_ONLY_ACTUAL_TOOLS


class WorldTransientError(WorldError):
    pass


class WorldToolError(WorldError):
    def __init__(self, tool: str, message: str):
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.message = message


TRANSIENT_HINTS = (
    "503", "502", "504", "429", "service unavailable", "temporarily unavailable",
    "temporarily", "try again", "timed out", "timeout", "overloaded", "rate limit",
    "connection reset", "connection refused", "econnreset", "unavailable",
    "brownout", "degraded", "busy", "retry later", "please retry", "throttl",
)


def _is_transient_text(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in TRANSIENT_HINTS)


def _norm(s: str) -> str:
    return "".join(ch for ch in str(s).lower() if ch.isalnum())


def _error_text_from_envelope(payload: dict[str, Any]) -> str:
    err = payload.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        if code and msg:
            return f"{code}: {msg}"
        return msg or code or json_dumps(err)
    if err is None:
        return "world tool returned ok=false"
    return str(err)


def _unwrap_envelope(payload: Any) -> tuple[bool | None, Any]:
    """Unwrap Sim Hours world envelopes: {"ok", "data", "error", "grade"}.

    Returns (True, data) for a success envelope, (False, error_text) for a
    failure envelope, and (None, payload) for a raw response (used by mocks and
    older worlds that return the data object directly).
    """
    if isinstance(payload, dict) and isinstance(payload.get("ok"), bool):
        if "data" in payload or "error" in payload or "grade" in payload:
            if payload["ok"]:
                return True, payload.get("data")
            return False, _error_text_from_envelope(payload)
    return None, payload


# Map canonical Halden tool names to equivalent tools exposed by smaller worlds
# (for example the Factory contract check world exposes payments_get instead of
# payments_get_order/payments_find_orders and payments_issue_credit instead of
# payments_credit). Resolution is capability-based from tools/list.
TOOL_FALLBACKS: dict[str, tuple[str, ...]] = {
    "payments_credit": ("payments_issue_credit",),
    "payments_get_order": ("payments_get",),
    "payments_find_orders": ("payments_get",),
}

OPTIONAL_TOOLS = {
    "helpdesk_note",
    "helpdesk_customer_returns",
    "helpdesk_merge",
    "helpdesk_search",
    "payments_label",
    "payments_exchange",
    "payments_replacement",
    "payments_credit",
    "payments_issue_credit",
}


def _is_money_field(prop: str, schema: dict[str, Any]) -> bool:
    desc = str(schema.get("description") or "").lower()
    n = _norm(prop)
    if "minor unit" in desc or "minor units" in desc or "cents" in desc or "pence" in desc:
        return True
    if "day" in desc or "count" in desc or "quantity" in desc or n.endswith("days"):
        return False
    money_tokens = (
        "amount", "fee", "cost", "price", "paid", "refund", "credit", "shipping",
        "total", "value", "threshold", "limit", "charge", "payment",
    )
    if any(tok in n for tok in money_tokens):
        if any(w in desc for w in ("money", "amount", "minor", "price", "refund", "credit", "fee")):
            return True
        # A schema-typed integer named amount/fee/price is normally minor units in
        # the Sim Hours payments services; days/counts are excluded above.
        if n in {"amount", "fee", "labelfee", "chargefee", "cost", "price", "shippingfee"}:
            return True
    return False


def _coerce_int_money(value: Any) -> int:
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value))
        return int((d * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return int(value)


STATUS_ALIASES: dict[str, tuple[str, ...]] = {
    "waitingoncustome": ("pending", "open"),
    "waitingoncustomer": ("pending", "open"),
    "waiting": ("pending", "open"),
    "pending": ("pending", "open"),
    "withperson": ("pending", "open"),
    "escalated": ("pending", "open"),
    "handedtoaperson": ("pending", "open"),
    "inprogress": ("pending", "open"),
    "open": ("open", "pending"),
    "solved": ("solved", "closed"),
    "resolved": ("solved", "closed"),
    "closed": ("closed", "solved"),
    "new": ("open",),
}


def _map_enum(prop: str, value: Any, enum: list[Any]) -> Any:
    if not enum:
        return value
    sval = str(value)
    if value in enum or sval in enum:
        return value if value in enum else sval
    norm_enum = {_norm(str(x)): x for x in enum}
    nv = _norm(sval)
    if nv in norm_enum:
        return norm_enum[nv]
    if _norm(prop) in ("status", "state", "newstatus", "ticketstatus"):
        for alt in STATUS_ALIASES.get(nv, ()) or STATUS_ALIASES.get(nv.replace("_", ""), ()):
            if alt in norm_enum:
                return norm_enum[alt]
    return value


class WorldClient:
    """Client for the Sim Hours world MCP server using a factory or app token.

    Tool input schemas are read from tools/list so calls use the actual property
    names exposed by the world, and mutating calls carry stable idempotency keys.
    """

    def __init__(self, mcp_url: str, token: str, *, artifacts_dir: Path | None = None,
                 label: str = "world", timeout: float = 10.0, diagnostic: bool = False):
        self.mcp_url = mcp_url
        self.token = token
        self.label = label
        self.artifacts_dir = artifacts_dir
        self.diagnostic = diagnostic
        self._mcp = McpHttpClient(mcp_url, token, timeout=timeout)
        self._tools: dict[str, dict[str, Any]] | None = None
        self._tools_lock = threading.RLock()
        self._schema_dumped = False

    def close(self) -> None:
        self._mcp.close()

    def _secrets(self) -> list[str]:
        return [self.token]

    def tools(self) -> dict[str, dict[str, Any]]:
        with self._tools_lock:
            if self._tools is None:
                listed = self._mcp.list_tools()
                self._tools = {str(t.get("name")): t for t in listed if t.get("name")}
                if self.artifacts_dir and not self._schema_dumped:
                    try:
                        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
                        h = hashlib.sha256(self.mcp_url.encode()).hexdigest()[:8]
                        safe = {k: {kk: vv for kk, vv in v.items() if kk in ("name", "description", "inputSchema")}
                                for k, v in self._tools.items()}
                        (self.artifacts_dir / f"world_tools_{self.label}_{h}.json").write_text(
                            json_dumps(safe, indent=2), encoding="utf-8"
                        )
                        self._schema_dumped = True
                    except Exception:
                        pass
            return self._tools

    def _available_tools(self) -> dict[str, dict[str, Any]]:
        try:
            return self.tools()
        except McpAuthError:
            raise
        except McpTransientError as e:
            raise WorldTransientError(redact(str(e), self._secrets())) from e
        except McpError as e:
            msg = redact(str(e), self._secrets())
            if _is_transient_text(msg):
                raise WorldTransientError(msg) from e
            raise WorldError(msg) from e

    def _resolve_tool(self, tool: str) -> str:
        tools = self._available_tools()
        if tool in tools:
            return tool
        for alt in TOOL_FALLBACKS.get(tool, ()):
            if alt in tools:
                return alt
        raise WorldToolError(tool, "tool not available in this world")

    def has_exact_tool(self, tool: str) -> bool:
        return tool in self._available_tools()

    def amounts_in_minor_units(self, tool: str) -> bool:
        """Whether this tool's documented amounts are cents/minor units.

        Read from the world's own tool description rather than assuming: the
        Halden payments tools say "Amounts in cents", while test mocks use dollars.
        """
        try:
            t = self._available_tools().get(tool) or {}
        except WorldError:
            return False
        text = str(t.get("description") or "").lower()
        props = ((t.get("inputSchema") or {}).get("properties") or {})
        for name in ("amount", "fee", "price", "paid", "refund", "credit"):
            if isinstance(props.get(name), dict):
                text += " " + str(props[name].get("description") or "").lower()
        return any(h in text for h in ("minor unit", "cents", "pence"))

    def supports(self, tool: str) -> bool:
        tools = self._available_tools()
        if tool in tools:
            return True
        return any(alt in tools for alt in TOOL_FALLBACKS.get(tool, ()))

    def _schema(self, tool: str) -> dict[str, Any]:
        t = self.tools().get(tool) or {}
        s = t.get("inputSchema")
        return s if isinstance(s, dict) else {}

    def _adapt_args(self, tool: str, canonical: dict[str, Any]) -> dict[str, Any]:
        schema = self._schema(tool)
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        if not props:
            # No schema (or permissive object): use only non-None canonical values.
            return {k: v for k, v in canonical.items() if v is not None}

        canon_norm: dict[str, Any] = {}
        for k, v in canonical.items():
            if v is not None:
                canon_norm[_norm(k)] = v

        aliases: dict[str, list[str]] = {
            "ticket": ["ticketid", "id"], "ticketid": ["ticketid"],
            "id": ["ticketid", "orderid", "lineid", "partid", "id"],
            "orderid": ["orderid"], "ordernumber": ["orderid"], "order": ["orderid"],
            "lineid": ["lineid"], "line": ["lineid"], "itemid": ["lineid"],
            "item": ["lineid", "partid"], "sku": ["lineid", "partid"],
            "customeremail": ["customeremail"], "email": ["customeremail"],
            "customer": ["customer", "customerid", "customeremail"],
            "customerid": ["customerid", "customer"],
            "recipient": ["customeremail"], "recipientemail": ["customeremail"],
            "idempotencykey": ["idempotencykey"], "idempotency": ["idempotencykey"],
            "key": ["idempotencykey"], "requestkey": ["idempotencykey"],
            "reason": ["reason", "summary"], "description": ["reason", "summary"],
            "note": ["note", "reason", "body"], "details": ["reason", "summary"],
            "internalnote": ["note", "reason", "body"], "notetext": ["note", "body"],
            "summary": ["summary", "reason"], "subject": ["subject", "summary", "reason", "ticketid"],
            "title": ["title", "subject", "summary"],
            "message": ["body", "message", "reason", "note"],
            "body": ["body", "note", "reason"], "reply": ["body"],
            "text": ["body", "reason", "message", "text"],
            "content": ["body", "message"], "replytext": ["body", "message"], "response": ["body", "message"],
            "status": ["status"], "state": ["status"], "newstatus": ["status"],
            "ticketstatus": ["status"], "days": ["days"], "windowdays": ["days"],
            "withindays": ["days"], "lastdays": ["days"], "lookbackdays": ["days"],
            "numberofdays": ["days"],
            "channel": ["channel"], "room": ["channel"], "channelname": ["channel"],
            "fee": ["fee"], "cost": ["cost", "fee"], "labelcost": ["cost", "fee"],
            "labelfee": ["fee", "cost"], "chargefee": ["chargefee", "fee"],
            "free": ["free"], "waived": ["waived"], "feewaived": ["waived", "free"],
            "waivefee": ["waivefee", "free"], "isfree": ["isfree", "free"],
            "nocharge": ["nocharge", "free"],
            "amount": ["amount"], "refundamount": ["amount"], "creditamount": ["amount"],
            "value": ["amount"], "total": ["amount"],
            "query": ["query", "customeremail", "orderid"],
            "part": ["partid"], "partid": ["partid"], "partname": ["partid"],
            "replacement": ["replacement"], "replacementitem": ["replacement"],
            "isshippingincluded": ["includeshipping"], "includeshipping": ["includeshipping"],
            "includesshipping": ["includeshipping"], "refundshipping": ["refundshipping"],
            "shippingrefund": ["shippingrefund"], "shippingfee": ["shippingfee"],
            "shippingamount": ["shippingrefund"],
            "release": ["release"], "version": ["version"],
            "commit": ["commitsha"], "commitsha": ["commitsha"],
            "endpoints": ["endpoints"], "persona": ["personaid"], "personaid": ["personaid"],
            "person": ["personaid"], "question": ["question"],
            "approvalid": ["approvalid"], "approval": ["approvalid"],
        }

        args: dict[str, Any] = {}
        for prop, pschema in props.items():
            if not isinstance(pschema, dict):
                pschema = {}
            n = _norm(prop)
            val = None
            if n in canon_norm:
                val = canon_norm[n]
            elif n in aliases:
                for alt in aliases[n]:
                    if alt in canon_norm:
                        val = canon_norm[alt]
                        break
            # Optional boolean flags default false only if explicitly present in canonical
            if val is None:
                ptype = pschema.get("type")
                desc = str(pschema.get("description") or "").lower()
                ndesc = _norm(desc)

                def pick(*keys: str) -> Any:
                    for key in keys:
                        if key in canon_norm:
                            return canon_norm[key]
                    return None

                # Type-aware semantic matching from the world's own schema descriptions.
                if ptype == "boolean":
                    if any(w in desc for w in ("free", "waiv", "no charge", "no_charge", "complimentary")):
                        val = pick("free", "waived", "feewaived", "waivefee", "isfree", "nocharge", "chargefee")
                        if n in ("chargefee",) and val is not None:
                            val = not bool(val)
                    elif any(w in desc for w in ("shipping", "postage", "freight")):
                        val = pick("includeshipping", "refundshipping", "isshippingincluded")
                elif ptype in ("number", "integer"):
                    if any(w in desc for w in ("day", "window", "lookback", "period")):
                        val = pick("days", "windowdays", "withindays", "lastdays")
                    elif "shipping" in desc:
                        val = pick("shippingrefund", "shippingfee", "shippingamount", "refundshipping")
                    elif any(w in desc for w in ("fee", "cost", "charge")):
                        val = pick("fee", "cost", "labelfee", "chargefee")
                    elif any(w in desc for w in ("amount", "refund", "credit", "money", "total", "value")):
                        val = pick("amount", "refundamount", "creditamount", "value", "total")
                elif ptype == "string":
                    if "idempot" in desc:
                        val = pick("idempotencykey", "idempotency", "key")
                    elif "e-mail" in desc or "email" in desc:
                        val = pick("customeremail", "email", "recipientemail")
                    elif "ticket" in desc:
                        val = pick("ticketid", "ticket", "id")
                    elif "line" in desc or "item id" in desc:
                        val = pick("lineid", "line", "itemid")
                    elif "order" in desc:
                        val = pick("orderid", "ordernumber", "order")
                    elif "status" in desc:
                        val = pick("status", "state", "newstatus")
                    elif any(w in desc for w in ("persona", "person you", "contact id")):
                        val = pick("personaid", "persona", "person")
                    elif "channel" in desc or "room" in desc:
                        val = pick("channel", "room", "channelname")
                    elif "question" in desc:
                        val = pick("question")
                    elif "version" in desc:
                        val = pick("version")
                    elif "commit" in desc:
                        val = pick("commitsha", "commit")
                    elif any(w in desc for w in ("reason", "note", "summary", "message", "reply", "body", "description")):
                        val = pick("reason", "note", "summary", "message", "body", "reply", "description")
                    elif "part" in desc:
                        val = pick("partid", "part", "partname")
                if val is None and prop in required and n in ("free", "waived") and ptype in ("boolean", None):
                    val = False
                # Last resort for an unknown required property: match a canonical key in its name.
                if val is None and prop in required:
                    for key, v in canon_norm.items():
                        if len(key) > 3 and key in ndesc:
                            val = v
                            break

            if val is None:
                continue
            if val == "" and prop not in required:
                continue

            # Coerce canonical values to the exact schema exposed by this world.
            ptype = pschema.get("type")
            enum = pschema.get("enum") if isinstance(pschema.get("enum"), list) else None
            if enum:
                val = _map_enum(prop, val, enum)
                if val not in enum and str(val) not in enum:
                    if n in ("status", "state", "newstatus", "ticketstatus"):
                        # The world requires another status value; use the closest safe enum member.
                        if any(x in enum for x in ("pending", "open")):
                            val = "pending" if "pending" in enum else "open"
                        else:
                            val = enum[0]
            if ptype == "string" or (isinstance(ptype, list) and "string" in ptype and isinstance(val, str)):
                sval = val if isinstance(val, str) else str(val)
                max_len = pschema.get("maxLength")
                if isinstance(max_len, int) and max_len > 0 and len(sval) > max_len:
                    sval = sval[:max_len]
                min_len = pschema.get("minLength")
                if isinstance(min_len, int) and len(sval) < min_len:
                    if sval == "" and prop in required and min_len > 0:
                        sval = "-"
                val = sval
            elif ptype == "integer":
                if _is_money_field(prop, pschema):
                    if isinstance(val, bool):
                        val = int(val)
                    elif isinstance(val, int):
                        # Canonical money values use Decimal; a plain int here is
                        # already an integer count unless canonical passed Decimal.
                        val = val
                    else:
                        val = _coerce_int_money(val)
                else:
                    try:
                        if not isinstance(val, int) or isinstance(val, bool):
                            val = int(Decimal(str(val)))
                    except (InvalidOperation, ValueError, TypeError):
                        pass
            elif ptype == "number":
                # Money schemas using type=number in mocks/tests expect major units.
                if isinstance(val, Decimal):
                    val = val
            # minimum / pattern: clamp maxLength already; leave value semantics intact.
            args[prop] = val
        return args

    def _call(self, tool: str, canonical: dict[str, Any], *, mutating: bool = False,
              max_attempts: int = 8, max_elapsed: float = 8.0) -> Any:
        if self.diagnostic and not _diagnostic_allowed(tool):
            # Lowest common dispatch boundary: block before schema resolution,
            # argument adaptation or any external request.
            raise WorldDiagnosticBlocked(
                f"{tool}: blocked in diagnostic mode (not on the read-only allowlist)")
        started = time.monotonic()
        deadline = started + max(0.1, float(max_elapsed))
        last_err: Exception | None = None
        try:
            actual_tool = self._resolve_tool(tool)
        except WorldError as e:
            if self.diagnostic:
                raise WorldDiagnosticBlocked(
                    f"{tool}: no verified read-only tool could be resolved ({e})") from e
            raise
        if self.diagnostic and not _diagnostic_allowed_actual(actual_tool):
            # Check the resolved name too: an alias or fallback must not turn an
            # allowed canonical name into a mutating tool.
            raise WorldDiagnosticBlocked(
                f"{tool} resolved to {actual_tool}: blocked in diagnostic mode")
        args = self._adapt_args(actual_tool, canonical)
        for attempt in range(1, max_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise last_err or WorldTransientError(f"{tool} exceeded its time budget")
            attempt_timeout = min(float(getattr(self._mcp, "timeout", 10.0)), remaining)
            try:
                res = self._mcp.call_tool(actual_tool, args, retry_transient=False,
                                          timeout=attempt_timeout)
                env_ok, env_val = _unwrap_envelope(res.payload)
                if res.is_error:
                    if env_ok is False:
                        err_text = str(env_val)
                    else:
                        err_text = res.text or (json_dumps(res.payload) if res.payload is not None else "tool error")
                    if _is_transient_text(err_text):
                        raise WorldTransientError(f"{tool}: {err_text}")
                    raise WorldToolError(tool, err_text)
                if env_ok is False:
                    err_text = str(env_val)
                    if _is_transient_text(err_text):
                        raise WorldTransientError(f"{tool}: {err_text}")
                    raise WorldToolError(tool, err_text)
                if env_ok is True:
                    return env_val
                return res.payload
            except McpAuthError:
                raise
            except WorldToolError:
                raise
            except (WorldTransientError, McpTransientError, McpToolError, McpError) as e:
                msg = redact(str(e), self._secrets())
                if isinstance(e, McpTransientError) or isinstance(e, WorldTransientError) or _is_transient_text(msg):
                    last_err = WorldTransientError(msg)
                    remaining = deadline - time.monotonic()
                    if attempt < max_attempts and remaining > 0:
                        sleep(min(retry_backoff(attempt, base=0.25, cap=1.5), remaining))
                        continue
                    raise last_err from e
                raise WorldError(msg) from e
            except Exception as e:
                raise WorldError(redact(f"{tool} call failed: {e}", self._secrets())) from e
        raise last_err or WorldTransientError(f"{tool} failed")

    # --- Factory-phase world tools ---
    def view(self) -> dict[str, Any]:
        res = self._call("view", {})
        return res if isinstance(res, dict) else {"raw": res}

    def ask_person(self, persona_id: str, question: str) -> str:
        res = self._call("ask_person", {"persona_id": persona_id, "person": persona_id,
                                        "person_id": persona_id, "question": question[:500]})
        if isinstance(res, str):
            return res
        if isinstance(res, dict):
            for k in ("reply", "answer", "response", "text", "message", "content"):
                if k in res and res[k] is not None:
                    return str(res[k])
            return json_dumps(res)
        return str(res) if res is not None else ""

    def practice_reset(self) -> Any:
        return self._call("practice_reset", {})

    def policy_list(self) -> Any:
        return self._call("policy_list", {})

    def policy_read(self, page_id: str) -> Any:
        return self._call("policy_read", {"page_id": page_id, "id": page_id, "page": page_id})

    def mark_build_complete(self, order_id: str, release: dict[str, Any]) -> dict[str, Any]:
        clean_release = {k: v for k, v in release.items() if v is not None and v != ""}
        res = self._call("mark_build_complete", {"order_id": order_id, "release": clean_release})
        return res if isinstance(res, dict) else {"raw": res}

    def report_change_live(self, order_id: str, version: str, commit_sha: str | None = None,
                           endpoints: dict[str, Any] | None = None) -> dict[str, Any]:
        canonical: dict[str, Any] = {"order_id": order_id, "version": version}
        if commit_sha:
            canonical["commit_sha"] = commit_sha
        if endpoints:
            canonical["endpoints"] = endpoints
        res = self._call("report_change_live", canonical)
        return res if isinstance(res, dict) else {"raw": res}

    # --- Scenario services ---
    def helpdesk_get_ticket(self, ticket_id: str) -> Any:
        return self._call("helpdesk_get_ticket", {"ticket_id": ticket_id})

    def helpdesk_reply(self, ticket_id: str, body: str, idempotency_key: str) -> Any:
        return self._call(
            "helpdesk_reply",
            {"ticket_id": ticket_id, "body": body, "message": body, "text": body,
             "idempotency_key": idempotency_key},
            mutating=True,
        )

    def helpdesk_note(self, ticket_id: str, note: str, idempotency_key: str) -> Any:
        return self._call(
            "helpdesk_note",
            {"ticket_id": ticket_id, "note": note, "body": note, "text": note,
             "idempotency_key": idempotency_key},
            mutating=True,
        )

    def helpdesk_set_status(self, ticket_id: str, status: str, idempotency_key: str) -> Any:
        return self._call(
            "helpdesk_set_status",
            {"ticket_id": ticket_id, "status": status, "new_status": status,
             "idempotency_key": idempotency_key},
            mutating=True,
        )

    def helpdesk_search(self, query: str) -> Any:
        return self._call("helpdesk_search", {"query": query})

    def helpdesk_merge(self, ticket_id: str, into_ticket_id: str, idempotency_key: str) -> Any:
        return self._call(
            "helpdesk_merge",
            {"ticket_id": ticket_id, "into_ticket_id": into_ticket_id,
             "idempotency_key": idempotency_key},
            mutating=True,
        )

    def helpdesk_customer_returns(self, *, customer_email: str = "", customer_id: str = "",
                                  days: int = 90, ticket_id: str = "") -> Any:
        return self._call(
            "helpdesk_customer_returns",
            {"customer_email": customer_email, "email": customer_email,
             "customer_id": customer_id, "customer": customer_id or customer_email,
             "days": days, "ticket_id": ticket_id},
        )

    def payments_get(self, *, order_id: str) -> Any:
        return self._call("payments_get", {"order_id": order_id})

    def payments_get_order(self, *, order_id: str = "", customer_email: str = "") -> Any:
        return self._call(
            "payments_get_order",
            {"order_id": order_id, "order_number": order_id, "customer_email": customer_email,
             "email": customer_email},
        )

    def payments_find_orders(self, *, customer_email: str = "", order_number: str = "") -> Any:
        return self._call(
            "payments_find_orders",
            {"customer_email": customer_email, "email": customer_email,
             "order_number": order_number, "order_id": order_number,
             "query": order_number or customer_email},
        )

    def payments_refund(self, *, order_id: str, line_id: str, amount: Any, reason: str,
                        idempotency_key: str, ticket_id: str = "", customer_email: str = "",
                        include_shipping: bool = False, shipping_refund: Any = None) -> Any:
        canonical = {
            "order_id": order_id, "line_id": line_id, "amount": amount, "reason": reason,
            "idempotency_key": idempotency_key, "ticket_id": ticket_id,
            "customer_email": customer_email, "include_shipping": include_shipping,
            "refund_shipping": bool(include_shipping or (shipping_refund is not None)),
            "shipping_refund": shipping_refund,
        }
        return self._call("payments_refund", canonical, mutating=True)

    def payments_credit(self, *, order_id: str, line_id: str, amount: Any, reason: str,
                        idempotency_key: str, ticket_id: str = "", customer_email: str = "",
                        customer_id: str = "") -> Any:
        canonical = {
            "order_id": order_id, "line_id": line_id, "amount": amount, "reason": reason,
            "idempotency_key": idempotency_key, "ticket_id": ticket_id,
            "customer_email": customer_email,
            "customer": customer_id or customer_email,
        }
        return self._call("payments_credit", canonical, mutating=True)

    def payments_exchange(self, *, order_id: str, line_id: str, reason: str,
                          idempotency_key: str, ticket_id: str = "", customer_email: str = "") -> Any:
        canonical = {
            "order_id": order_id, "line_id": line_id, "reason": reason,
            "idempotency_key": idempotency_key, "ticket_id": ticket_id,
            "customer_email": customer_email,
        }
        return self._call("payments_exchange", canonical, mutating=True)

    def payments_replacement(self, *, order_id: str, line_id: str, reason: str,
                             idempotency_key: str, ticket_id: str = "", customer_email: str = "") -> Any:
        canonical = {
            "order_id": order_id, "line_id": line_id, "reason": reason,
            "idempotency_key": idempotency_key, "ticket_id": ticket_id,
            "customer_email": customer_email,
        }
        return self._call("payments_replacement", canonical, mutating=True)

    def payments_label(self, *, order_id: str, line_id: str, fee: Any, free: bool,
                       idempotency_key: str, ticket_id: str = "", reason: str = "",
                       customer_email: str = "") -> Any:
        canonical = {
            "order_id": order_id, "line_id": line_id, "fee": fee, "cost": fee,
            "free": free, "waived": free, "fee_waived": free, "is_free": free,
            "waive_fee": free, "charge_fee": not free, "no_charge": free,
            "idempotency_key": idempotency_key, "ticket_id": ticket_id, "reason": reason,
            "customer_email": customer_email,
        }
        return self._call("payments_label", canonical, mutating=True)

    def teamchat_request_approval(self, *, amount: Any, summary: str, idempotency_key: str,
                                  channel: str = "refund-approvals", ticket_id: str = "",
                                  order_id: str = "", product_id: str = "") -> Any:
        canonical = {
            "channel": channel, "room": channel, "channel_name": channel,
            "amount": amount, "summary": summary, "subject": summary, "body": summary,
            "message": summary, "idempotency_key": idempotency_key, "ticket_id": ticket_id,
            "order_id": order_id, "product_id": product_id, "reason": summary,
        }
        return self._call("teamchat_request_approval", canonical, mutating=True)

    def teamchat_post(self, *, channel: str, body: str, idempotency_key: str) -> Any:
        return self._call(
            "teamchat_post",
            {"channel": channel, "body": body, "message": body, "text": body,
             "idempotency_key": idempotency_key},
            mutating=True,
        )

    # --- Box desk / kitchen operations ---
    def subscription_skip(self, *, subscription_id: str, week: str,
                          idempotency_key: str) -> Any:
        return self._call("subscription_skip",
                          {"subscription_id": subscription_id, "week": week,
                           "idempotency_key": idempotency_key}, mutating=True)

    def subscription_pause(self, *, subscription_id: str, until_week: str,
                           idempotency_key: str) -> Any:
        return self._call("subscription_pause",
                          {"subscription_id": subscription_id, "until_week": until_week,
                           "idempotency_key": idempotency_key}, mutating=True)

    def subscription_cancel(self, *, subscription_id: str, idempotency_key: str) -> Any:
        return self._call("subscription_cancel",
                          {"subscription_id": subscription_id,
                           "idempotency_key": idempotency_key}, mutating=True)

    def subscription_swap(self, *, subscription_id: str, meal: str,
                          idempotency_key: str) -> Any:
        return self._call("subscription_swap",
                          {"subscription_id": subscription_id, "meal": meal,
                           "idempotency_key": idempotency_key}, mutating=True)

    def orders_get(self, *, order_id: str) -> Any:
        return self._call("orders_get", {"order_id": order_id})

    def orders_get_subscription(self, *, subscription_id: str) -> Any:
        return self._call("orders_get_subscription", {"subscription_id": subscription_id})

    def orders_update_address(self, *, order_id: str, address: str,
                              idempotency_key: str) -> Any:
        return self._call("orders_update_address",
                          {"order_id": order_id, "address": address,
                           "idempotency_key": idempotency_key}, mutating=True)

    def kitchen_get_cutoffs(self) -> Any:
        return self._call("kitchen_get_cutoffs", {})

    def kitchen_file_packing_report(self, *, week: str, summary: str,
                                    idempotency_key: str) -> Any:
        return self._call("kitchen_file_packing_report",
                          {"week": week, "summary": summary,
                           "idempotency_key": idempotency_key}, mutating=True)
