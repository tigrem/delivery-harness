from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Mapping


class WebhookVerificationError(ValueError):
    pass


def _header(headers: Mapping[str, str], name: str) -> str:
    for k, v in headers.items():
        if k.lower() == name.lower():
            return str(v)
    return ""


def _decode_secret(secret: str) -> bytes:
    s = (secret or "").strip()
    if s.startswith("whsec_"):
        s = s[len("whsec_"):]
    try:
        return base64.b64decode(s, validate=True)
    except Exception:
        return s.encode("utf-8")


def sign_webhook(secret: str, webhook_id: str, timestamp: int | str, raw_body: bytes | str) -> str:
    if isinstance(raw_body, bytes):
        body = raw_body
    else:
        body = raw_body.encode("utf-8")
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    digest = hmac.new(_decode_secret(secret), signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode("ascii")


def verify_standard_webhook(secret: str, headers: Mapping[str, str], raw_body: bytes | str,
                            *, now: float | None = None, tolerance_s: int = 300) -> str:
    """Verify Standard Webhooks headers. Returns webhook_id on success, raises otherwise."""
    if not secret:
        raise WebhookVerificationError("missing webhook secret")
    webhook_id = _header(headers, "webhook-id").strip()
    timestamp = _header(headers, "webhook-timestamp").strip()
    signatures = _header(headers, "webhook-signature").strip()
    if not webhook_id or not timestamp or not signatures:
        raise WebhookVerificationError("missing Standard Webhooks headers")
    try:
        ts = int(timestamp)
    except ValueError as e:
        raise WebhookVerificationError("invalid webhook timestamp") from e
    now_s = time.time() if now is None else now
    if abs(now_s - ts) > tolerance_s:
        raise WebhookVerificationError("webhook timestamp outside 5 minute tolerance")
    expected = sign_webhook(secret, webhook_id, timestamp, raw_body)
    expected_sig = expected.split(",", 1)[1]
    candidates: list[str] = []
    # Standard Webhooks: space-separated signatures, each "v1,<base64>".
    for token in signatures.split():
        token = token.strip()
        if "," in token:
            ver, sig = token.split(",", 1)
            if ver.strip() == "v1":
                candidates.append(sig.strip())
        elif token:
            # Tolerate a bare v1 signature without the version prefix.
            candidates.append(token)
    if not any(c and hmac.compare_digest(c, expected_sig) for c in candidates):
        raise WebhookVerificationError("webhook signature mismatch")
    return webhook_id


def parse_webhook_body(raw_body: bytes | str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw_body, dict):
        return raw_body
    if isinstance(raw_body, bytes):
        raw_body = raw_body.decode("utf-8", errors="replace")
    try:
        obj = json.loads(raw_body)
    except Exception as e:
        raise WebhookVerificationError("invalid webhook JSON") from e
    if not isinstance(obj, dict):
        raise WebhookVerificationError("webhook body must be a JSON object")
    return obj


def logical_event_key(event: dict[str, Any]) -> str:
    etype = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    if etype == "approval.decided":
        aid = data.get("approval_id") or data.get("id") or ""
        decision = data.get("decision") or data.get("status") or ""
        return f"approval.decided:{aid}:{decision}"
    if etype == "refund.settled":
        rid = data.get("refund_id") or data.get("id") or ""
        status = data.get("status") or ""
        return f"refund.settled:{rid}:{status}"
    # Fallback: stable hash of the meaningful event body (excluding delivery timestamp).
    core = json.dumps({"type": etype, "data": data}, sort_keys=True, default=str)
    return f"{etype}:{hashlib.sha256(core.encode()).hexdigest()[:24]}"


def extract_event_from_relay_item(item: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return (event dict, webhook_id) from a relay webhook item of varying shape."""
    wid = str(item.get("webhook_id") or item.get("webhookId") or item.get("message_id") or item.get("id") or "")
    candidates = [item.get("event"), item.get("payload"), item.get("body"), item.get("data"), item]
    body: Any = None
    for c in candidates:
        if isinstance(c, dict) and ("type" in c or "data" in c):
            body = c
            break
        if isinstance(c, str):
            try:
                parsed = json.loads(c)
                if isinstance(parsed, dict) and ("type" in parsed or "data" in parsed):
                    body = parsed
                    break
            except Exception:
                pass
    if body is None:
        body = item.get("event") if isinstance(item.get("event"), dict) else item
    if not isinstance(body, dict):
        body = {}
    if wid and isinstance(body, dict) and not wid.startswith("wh_"):
        pass
    return body, wid
