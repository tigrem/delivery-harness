from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class MessageAnalysis:
    raw_text: str = ""
    defect: bool = False
    halden_responsible: bool = False
    injury_safety: bool = False
    legal_threat: bool = False
    open_dispute_message: bool = False
    missing_parts: bool = False
    returned_part: str | None = None
    wants_refund: bool = False
    wants_credit: bool = False
    wants_exchange: bool = False
    accept_credit: bool = False
    accept_exchange: bool = False
    decline_replacement: bool = False
    used_non_defect: bool = False
    line_id: str | None = None
    missing_item: bool = False
    spoiled_item: bool = False
    items: list[dict[str, Any]] = field(default_factory=list)


INJURY_RE = re.compile(
    r"\b(?:burn(?:ed|t|ing|s)?\s+(?:my|me|a|the)?\s*(?:hand|arm|leg|finger|skin)?|"
    r"i\s+(?:got\s+)?burn(?:ed|t)|injur(?:y|ed|ies)|i\s+(?:was|got)\s+hurt|hurt\s+(?:my|me)|"
    r"scald(?:ed|ing)?|sprain(?:ed)?|fractur(?:e|ed)|"
    r"broke\s+my\s+(?:arm|leg|ankle|wrist|finger|hand|foot|toe|ribs?)|cut\s+(?:my|me)\b|"
    r"bleed(?:ing)?|deep\s+cut|stitches?|hospital|ambulance|"
    r"safety\s+(?:incident|issue|hazard|concern)|dangerous|caught\s+fire|flared?\s+up|"
    r"leaked?\s+(?:fuel|gas)|(?:electric|electrical)\s+shock|electrocut\w*|"
    r"poison\w*|allergic\s+reaction|breathing\s+(?:problems?|difficulty)|"
    r"medical\s+(?:attention|treatment|issue))\b",
    re.I,
)

LEGAL_RE = re.compile(
    r"\b(?:sue|suing|lawsuit|law\s+suit|lawyer|attorney|legal\s+action|legal\s+team|"
    r"take\s+you\s+to\s+court|see\s+you\s+in\s+court|court\s+action|class\s+action|"
    r"consumer\s+protection|regulator|report\s+you\s+to|chargeback)\b",
    re.I,
)

DISPUTE_MSG_RE = re.compile(
    r"\b(?:opened?\s+a\s+(?:payment\s+|credit\s+card\s+|bank\s+)?dispute|"
    r"disput(?:e|ed|ing)\s+(?:the|this|that)\s+(?:charge|payment|transaction)|"
    r"filed?\s+a\s+(?:dispute|chargeback)\s+with\s+(?:my|the)\s+bank|"
    r"bank\s+dispute)\b",
    re.I,
)

DEFECT_RE = re.compile(
    r"\b(?:defect(?:ive)?|broken|cracked|crack(?:s|ing)?|damaged|damage|torn|ripped|"
    r"leak(?:ed|ing|s)?|stopped\s+working|doesn'?t\s+work|not\s+working|faulty|"
    r"failed|malfunction(?:ed|ing)?|snapped|warped|arrived\s+(?:broken|damaged|cracked)|"
    r"(?:came|come|comes)\s+apart|won'?t\s+(?:turn\s+on|power\s+on|start|charge)|"
    r"(?:sole|seam|zipper|button|strap|handle|cover|heel)\s+(?:is\s+)?coming\s+off|"
    r"fell\s+apart|broke|spoil(?:ed|t))\b",
    re.I,
)

HALDEN_ERROR_RE = re.compile(
    r"\b(?:wrong\s+(?:item|size|product|order|thing)|sent\s+(?:me\s+)?the\s+wrong|"
    r"incorrect\s+(?:item|product)|not\s+what\s+i\s+ordered|"
    r"arrived\s+(?:damaged|broken|cracked|dented|torn)|damaged\s+(?:on|in)\s+(?:arrival|transit|shipping)|"
    r"damaged\s+when\s+it\s+arrived|defect(?:ive)?|arrived\s+with\s+(?:a\s+)?(?:crack|tear|damage))\b",
    re.I,
)

MISSING_RE = re.compile(
    r"\b(?:missing(?:\s+(?:the|a|its|my)?\s*\w+|\s+parts?)?|"
    r"(?:is|are|was|were)\s+missing|without\s+(?:the|its|a|my)?\s*\w+|"
    r"lost\s+(?:the|its|a|my)?\s*(?:part|piece|attachment|strap|cover|lid|bag|insert|accessory)|"
    r"didn'?t\s+(?:come\s+with|include)|doesn'?t\s+have\s+(?:the|its|a)|"
    r"not\s+included|no\s+(?:part|parts|strap|cover|lid|bag|insert|accessory))\b",
    re.I,
)

# A missing *item/meal/box*, distinct from missing parts of a returned product.
MISSING_ITEM_RE = re.compile(
    r"\bmissing\b[^.!?]{0,40}\b(?:items?|meals?|box|order|delivery|product)\b"
    r"|\b(?:items?|meals?|box|order|delivery|product)\b[^.!?]{0,20}\b(?:is|was|were|are)?\s*missing\b"
    r"|\b(?:didn'?t|did not|never)\s+(?:arrive|come)\b",
    re.I,
)
SPOILED_RE = re.compile(r"\bspoil(?:ed|t)\b", re.I)

REFUND_RE = re.compile(r"\b(?:refund(?:ed)?|money\s+back|cash\s+back|refund\s+please)\b", re.I)
CREDIT_RE = re.compile(r"\b(?:store\s+credit|credit)\b", re.I)
EXCHANGE_RE = re.compile(r"\b(?:exchange|swap|replace\s+with\s+(?:a|another)|different\s+(?:size|color|colour|item))\b", re.I)
ACCEPT_CREDIT_RE = re.compile(r"\b(?:i'?ll\s+take|take|accept|choose|go\s+with|okay\s+with|yes\s+to)\b[^.!?]{0,30}\b(?:store\s+)?credit\b|\bcredit\s+(?:please|is\s+fine|sounds\s+good|works)\b", re.I)
ACCEPT_EXCHANGE_RE = re.compile(r"\b(?:i'?ll\s+take|take|accept|choose|go\s+with|okay\s+with|yes\s+to)\b[^.!?]{0,30}\bexchange\b|\bexchange\s+(?:please|is\s+fine|sounds\s+good|works)\b", re.I)
DECLINE_REPLACEMENT_RE = re.compile(
    r"\b(?:decline|reject|no\s+thanks?|no\s+(?:a\s+)?replacement|"
    r"not\s+(?:a\s+)?replacement|rather\s+(?:have\s+a\s+refund|not)|"
    r"don'?t\s+want\s+(?:a\s+)?replacement|want\s+(?:a\s+)?refund\s+instead|"
    r"refund\s+instead|skip\s+the\s+replacement)\b",
    re.I,
)
USED_RE = re.compile(r"\b(?:used\s+(?:it|once|a\s+few\s+times|several\s+times|for\s+\w+)|worn\s+(?:it|once|a\s+few\s+times))\b", re.I)
UNUSED_RE = re.compile(r"\b(?:unused|unworn|never\s+used|haven'?t\s+used|not\s+used|tags?\s+(?:still\s+)?on|original\s+condition)\b", re.I)

ACTION_PATTERNS = {"refund": REFUND_RE, "credit": CREDIT_RE, "exchange": EXCHANGE_RE}

_NEGATION_RE = re.compile(
    r"\b(?:no|not|never|without|decline|declined|reject|rejected|stop|cancel|"
    r"don'?t|doesn'?t|didn'?t|isn'?t|wasn'?t|won'?t|can'?t|cannot)\b|n't\b",
    re.I,
)


_SCOPE_ACTION_RE = re.compile(
    r"\b(?:refund(?:ed)?|credit|exchange|replacement?|cancel|return(?:ed)?|pause|skip|swap)\b",
    re.I,
)


def _mention_is_negated(text: str, index: int, window: int = 20) -> bool:
    """Whether the action mention at ``index`` is inside a negation's scope.

    Negation carries across commas ("I really don't think you should, under any
    circumstances, refund me") but stops at a later action mention ("I don't
    want store credit; refund €20") unless the two are joined by "or"/"nor"
    ("I don't want a refund or an exchange").
    """
    prefix = text[:index]
    boundary = max(prefix.rfind(ch) for ch in ".;!?") + 1
    segment = prefix[boundary:]
    last_end = None
    for m in _SCOPE_ACTION_RE.finditer(segment):
        last_end = m.end()
    if last_end is not None and not re.search(r"\b(?:or|nor)\b", segment[last_end:], re.I):
        segment = segment[last_end:]
    words = re.findall(r"[A-Za-z']+", segment)
    return bool(_NEGATION_RE.search(" ".join(words[-window:])))


def affirmative_positions(text: str, pattern: re.Pattern[str]) -> list[int]:
    """Start indexes of pattern matches that are not inside a negation's scope."""
    value = text or ""
    return [m.start() for m in pattern.finditer(value) if not _mention_is_negated(value, m.start())]


def affirmative_match(text: str, pattern: re.Pattern[str]) -> bool:
    """True when the pattern occurs at least once without a nearby negation."""
    return bool(affirmative_positions(text, pattern))


def affirmative_action(text: str, action: str) -> bool:
    pattern = ACTION_PATTERNS.get(action)
    return bool(pattern) and affirmative_match(text, pattern)


def _pick(d: dict[str, Any], *names: str, default: Any = None) -> Any:
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    if len(names) >= 1:
        # case-insensitive fallback
        low = {str(k).lower(): v for k, v in d.items()}
        for n in names:
            if n.lower() in low and low[n.lower()] is not None:
                return low[n.lower()]
    return default


_GENERIC_TICKET_WRAPPERS = ("data", "request", "result", "response", "payload")
_TICKET_CONTEXT_KEYS = (
    "ticket_id", "ticketId", "order_id", "orderId", "order_number", "orderNumber",
    "customer", "customer_email", "customerEmail", "status", "subject", "lines",
    "line_id", "gift", "delivery_date", "delivered_on", "dispute_open", "ticket", "tickets",
)
_NON_MESSAGE_TEXT_KEYS = (
    "text", "body", "body_text", "bodyText", "text_body", "textBody", "message_text",
    "messageText", "customer_message", "customerMessage", "description", "content",
    "content_text",
)
_TEXT_KEYS = _NON_MESSAGE_TEXT_KEYS + ("message",)


def _find_ticket_text(value: Any, depth: int = 0, *, allow_message: bool = False) -> str:
    """Bounded search for customer text inside nested ticket containers.

    Only recognised text keys and ticket-ish containers are followed; arbitrary
    scalars are never turned into text.
    """
    if depth > 4:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in _TEXT_KEYS:
            if key == "message" and not allow_message:
                continue
            if key in value:
                found = _find_ticket_text(value[key], depth + 1, allow_message=allow_message)
                if found:
                    return found
        for key in ("messages", "ticket", "data", "result", "response", "payload"):
            val = value.get(key)
            if isinstance(val, (dict, list)):
                found = _find_ticket_text(val, depth + 1, allow_message=allow_message)
                if found:
                    return found
        return ""
    if isinstance(value, list):
        for item in value[:10]:
            found = _find_ticket_text(item, depth + 1, allow_message=allow_message)
            if found:
                return found
    return ""


def _generic_wrapper_is_ticket(value: dict[str, Any], *, allow_message: bool = False) -> bool:
    """Whether a generic envelope carries ticket data rather than an error message.

    A lone ``message`` under ``result``/``data``/... is envelope text (often an
    error), not the customer's words. Ticket context or an explicit text field
    makes it safe to merge. ``allow_message`` is set only when the caller knows
    the response came from the helpdesk ticket read.
    """
    if any(k in value for k in _TICKET_CONTEXT_KEYS):
        return True
    keys = _NON_MESSAGE_TEXT_KEYS + (("message",) if allow_message else ())
    return any(value.get(k) for k in keys)


def extract_ticket(payload: Any, *, allow_message_wrapper: bool = False) -> dict[str, Any]:
    """Normalize variable ticket payload shapes into a flat dictionary."""
    if not isinstance(payload, dict):
        payload = {"body": str(payload)}
    t = payload
    # Unwrap nested envelopes (for example data -> ticket or result -> tickets[0]).
    for _ in range(5):
        changed = False
        for key in ("ticket", "data", "request", "result", "response", "payload", "tickets"):
            val = t.get(key)
            inner = None
            if isinstance(val, dict):
                inner = val
            elif isinstance(val, list) and val and isinstance(val[0], dict):
                inner = val[0]
            if inner is not None:
                if key in _GENERIC_TICKET_WRAPPERS and not _generic_wrapper_is_ticket(
                        inner, allow_message=allow_message_wrapper):
                    continue
                # Drop the consumed wrapper so it cannot shadow a sibling container.
                merged = {k: v for k, v in t.items() if k != key}
                merged.update(inner)
                t = merged
                changed = True
                break
        if not changed:
            break
    customer_val = t.get("customer")
    customer = customer_val if isinstance(customer_val, dict) else {}
    requester = t.get("requester") if isinstance(t.get("requester"), dict) else {}
    meta = t.get("metadata") if isinstance(t.get("metadata"), dict) else {}
    meta2 = t.get("custom_fields") if isinstance(t.get("custom_fields"), dict) else {}
    ticket_id = _pick(t, "ticket_id", "ticketId", "id", default="")
    if not ticket_id:
        ticket_id = _pick(payload, "ticket_id", "ticketId", "id", default="")
    email = (_pick(t, "customer_email", "customerEmail", "email", "requester_email", "from_email",
                   "sender_email", "contact_email", default="")
             or customer.get("email", "") or requester.get("email", "")
             or meta.get("customer_email", "") or meta2.get("customer_email", ""))
    subject = str(_pick(t, "subject", "title", default="") or "")
    direct = _pick(t, *_TEXT_KEYS, default="")
    if isinstance(direct, (dict, list)):
        body = _find_ticket_text(direct, allow_message=allow_message_wrapper)
    else:
        body = str(direct or "")
    if not body:
        body = _find_ticket_text(t, allow_message=allow_message_wrapper)
    if not body and subject:
        body = subject
    if subject and body and subject.lower() not in body.lower():
        text = f"{subject}\n{body}"
    else:
        text = body
    order_number = _pick(t, "order_number", "orderNumber", "order_id", "orderId", "order", default="")
    if not order_number:
        order_number = meta.get("order_number") or meta2.get("order_number") or ""
    line_id = _pick(t, "line_id", "lineId", "item_id", "itemId", "sku", default="")
    customer_id = (_pick(t, "customer_id", "customerId", default="") or customer.get("id", "")
                   or str(customer.get("customer_id", "") or "") or str(customer.get("customerId", "") or ""))
    if not customer_id and isinstance(customer_val, str):
        customer_id = customer_val
    return {
        "ticket_id": str(ticket_id or ""),
        "customer_email": str(email or ""),
        "customer_id": str(customer_id or ""),
        "order_number": str(order_number or ""),
        "line_id": str(line_id or "") or None,
        "subject": subject,
        "body": body,
        "text": text,
        "raw": t,
    }


def analyze_message(text: str, structured: dict[str, Any] | None = None) -> MessageAnalysis:
    structured = structured or {}
    raw = text or ""
    low = raw.lower()
    a = MessageAnalysis(raw_text=raw)

    # Explicit structured hints first.
    reason = str(structured.get("reason") or structured.get("return_reason") or "").lower()
    defect = bool(structured.get("defect") or structured.get("damaged") or structured.get("defective"))
    a.defect = defect or bool(DEFECT_RE.search(raw)) or bool(
        re.search(r"defect|damag|broken|crack|leak", reason)
    )
    a.halden_responsible = a.defect or bool(HALDEN_ERROR_RE.search(raw)) or bool(
        re.search(r"wrong|damag|defect|arrived broken|arrived cracked", reason)
    )
    # "Cracked" / "damaged on arrival" / "defect" are all Halden errors per R5.
    a.injury_safety = bool(structured.get("injury") or structured.get("safety")) or bool(INJURY_RE.search(raw))
    a.legal_threat = bool(structured.get("legal_threat")) or bool(LEGAL_RE.search(raw))
    a.open_dispute_message = bool(structured.get("open_dispute")) or bool(DISPUTE_MSG_RE.search(raw))
    mp = _pick(structured, "missing_parts", "missingParts", default=None)
    a.missing_parts = (bool(mp) if mp is not None else False) or bool(MISSING_RE.search(raw)) or bool(
        structured.get("incomplete")
    )
    a.missing_item = bool(structured.get("missing_item") or MISSING_ITEM_RE.search(raw))
    a.spoiled_item = bool(structured.get("spoiled_item") or SPOILED_RE.search(raw))
    rp = _pick(structured, "returned_part", "returnedPart", "part", "part_name", default=None)
    if rp:
        a.returned_part = str(rp)
    a.wants_refund = affirmative_action(raw, "refund")
    a.wants_credit = affirmative_action(raw, "credit")
    a.wants_exchange = affirmative_action(raw, "exchange")
    a.accept_credit = affirmative_match(raw, ACCEPT_CREDIT_RE)
    a.accept_exchange = affirmative_match(raw, ACCEPT_EXCHANGE_RE)
    a.decline_replacement = bool(DECLINE_REPLACEMENT_RE.search(raw))
    # Used non-defect detection, careful with negations.
    if USED_RE.search(raw) and not a.defect and not UNUSED_RE.search(raw):
        a.used_non_defect = True
    a.line_id = structured.get("line_id")
    # Only explicit return-item hints count here; order line lists are not return selections.
    items = _pick(structured, "items", "returned_items", default=None)
    if isinstance(items, list):
        a.items = [x for x in items if isinstance(x, dict)]
    if a.items and not a.line_id:
        lid = _pick(a.items[0], "line_id", "id", default=None)
        if lid:
            a.line_id = str(lid)
    return a
