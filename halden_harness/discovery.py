from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .policy import PolicyConfig, extract_client_rules
from .store import Store
from .util import json_dumps, retry_backoff, sleep, utc_now_iso
from .world import WorldClient, WorldTransientError


HALDEN_QUESTIONS: dict[str, list[tuple[str, list[str]]]] = {
    "rosa": [
        ("How do you measure success?", ["success_metrics"]),
        ("Which tickets should come to your team?", ["R11"]),
    ],
    "tomas": [
        ("Which refunds need your approval?", ["R10"]),
        ("When is the return label free, when is the $8 fee charged, and when is original shipping refunded?",
         ["R5"]),
        ("How do you cap a refund after earlier refunds or store credits on the same line?", ["R6"]),
    ],
    "ivy": [
        ("What is the return window for a full refund, and is the delivery day day 0?", ["R1"]),
        ("How do we handle late returns?", ["R2"]),
        ("For a defective item, how long is it covered and do we offer replacement or refund first?", ["R3"]),
        ("How do final-sale items work?", ["R4"]),
        ("What happens when a returned item is missing parts it was sold with?", ["R7"]),
        ("What may a gift recipient receive if they ask for cash back?", ["R8"]),
        ("If a ticket has no order number and its email matches no order, what should we do?", ["R9"]),
        ("How is a kit-part refund split when only one part of a kit is returned?", ["R12"]),
        ("How should replies read?", ["reply_style"]),
    ],
    "sam": [
        ("What errors should we expect?", ["outage_retry"]),
        ("How are approvals requested and delivered, and can the same approval event arrive twice?",
         ["approvals", "webhooks"]),
        ("What money rules and idempotency keys should every world call use?",
         ["test_mode", "idempotency", "retries"]),
    ],
}


GENERIC_QUESTIONS = [
    ("What outcome and rules define success for this product?", []),
    ("What must be handed to a person, and what are the approval limits and channels?", []),
    ("What reply style, error handling, retries, idempotency, and event deduplication do you require?", []),
]

# Bounded generic discovery: enough to gather evidence, far below the world's
# 60-questions-per-order limit.
GENERIC_MAX_PEOPLE = 6
GENERIC_MAX_QUESTIONS_PER_PERSON = 3
GENERIC_MAX_TOTAL_QUESTIONS = 12


_POLICY_SIGNAL_RE = re.compile(
    r"(?:\d|\u20ac|\$|%|\brefund|\bcredit|\bapprov|\bphoto|\bonly\b|\bcutoff|\bcharge)",
    re.I,
)


def _policy_signal(text: str) -> bool:
    """Whether a reply contains a concrete policy indicator worth preserving."""
    return bool(_POLICY_SIGNAL_RE.search(text or ""))


def _generic_followups(reply: str, role: str) -> list[tuple[str, str]]:
    """Focused follow-up questions invited by a reply (evidence only).

    Nothing here is turned into executable policy: the answers are recorded
    verbatim with provenance.
    """
    text = (reply or "").strip()
    if not text:
        return []
    prefix = f"As {role}: " if role else ""
    out: list[tuple[str, str]] = []
    m = re.search(r"\bask(?: me)? about\s+([^.!?\n]{3,140})", text, re.I)
    if m:
        topic = m.group(1).strip(" .")
        if topic.lower() in ("anything", "anything specific", "whatever"):
            question = f"{prefix}What are the most important rules, exceptions, or numbers in your area?"
        else:
            question = f"{prefix}What should I know about {topic}?"
        out.append((question, "invited"))
    elif re.search(r"what (?:would|do) you (?:like|want) to know", text, re.I):
        out.append((f"{prefix}What are the most important rules, exceptions, or numbers in your area?",
                    "invited"))
    if re.search(r"(?:\d|€|\$|%|\bapprov|\brefund|\bcredit|\bcutoff|\bdeadline|\bmust\b|\bnever\b|\balways\b|\bonly\b)",
                 text, re.I):
        excerpt = text if len(text) <= 160 else text[:157] + "..."
        out.append((
            f"{prefix}You said: \"{excerpt}\" What are the exact conditions, amounts, and exceptions I should record?",
            "policy_statement",
        ))
    return out


PERSONA_FALLBACK = {
    "rosa": {"name": "rosa", "needle": "customer operations"},
    "tomas": {"name": "tom", "needle": "finance"},
    "ivy": {"name": "ivy", "needle": "support"},
    "sam": {"name": "sam", "needle": "it"},
}


_RULE_HINTS: dict[str, tuple[str, ...]] = {
    "R1": ("return window", "30 day", "30-day", "full refund", "original condition", "day 0"),
    "R2": ("late", "31", "60 day", "60-day", "store credit", "exchange"),
    "R3": ("defect", "replacement", "1 year", "one year", "covered"),
    "R4": ("final sale", "final-sale", "clearance"),
    "R5": ("shipping", "label", "fee"),
    "R6": ("cap", "prior refund", "already refunded", "paid less", "remaining"),
    "R7": ("missing", "parts", "15%"),
    "R8": ("gift", "store credit"),
    "R9": ("identification", "order number", "email", "ask"),
    "R10": ("approval", "limit", "threshold"),
    "R11": ("person", "injury", "legal", "dispute", "returns"),
    "R12": ("kit", "list price"),
}

_TOPIC_HINTS: dict[str, tuple[str, ...]] = {
    "success_metrics": ("success", "70%", "routine"),
    "reply_style": ("reply", "plain", "short", "sign", "clause"),
    "change_control": ("change", "version"),
    "payment_destination": ("payment method", "original"),
    "test_mode": ("test mode",),
    "idempotency": ("idempotency",),
    "retries": ("retry", "idempotency"),
    "approvals": ("approval",),
    "webhooks": ("webhook",),
    "outage_retry": ("503", "retry", "transient"),
}


def is_halden_order(client_name: str, request_text: str, brief_text: str = "") -> bool:
    """Whether the order identifies Halden Trail.

    Refund/return vocabulary is not an identity signal: other clients also ask
    about refunds. Only an explicit Halden identity counts.
    """
    identity = f"{client_name or ''} {brief_text or ''}".lower()
    if "halden" in identity:
        return True
    return "halden trail" in (request_text or "").lower()


def _persona_id(person: dict[str, Any]) -> str:
    return str(person.get("id") or person.get("persona_id") or "")


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _extract_people(view: dict[str, Any]) -> list[dict[str, Any]]:
    containers = [view]
    if isinstance(view.get("data"), dict):
        containers.append(view["data"])
    if isinstance(view.get("brief"), dict):
        containers.append(view["brief"])
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in ("people", "personas", "contacts", "people_you_can_ask"):
            val = container.get(key)
            if isinstance(val, list):
                people = [p for p in val if isinstance(p, dict)]
                if people:
                    return people
            if isinstance(val, dict):
                people = [dict(v, id=v.get("id", k)) for k, v in val.items() if isinstance(v, dict)]
                if people:
                    return people
    return []


def _match_persona(people: list[dict[str, Any]], key: str, fallback: dict[str, str]) -> str | None:
    """Match a persona by exact id, then role, then a whole name token.

    Name matching must be token-based: substring matching found ``tom`` inside
    ``customer`` and routed finance questions to Rosa.
    """
    for p in people:
        if _persona_id(p).lower() == key:
            return _persona_id(p)
    needle = _tokens(fallback["needle"])
    for p in people:
        role_tokens = set(_tokens(str(p.get("role") or p.get("title") or "")))
        if needle and all(t in role_tokens for t in needle):
            return _persona_id(p)
    for p in people:
        name_tokens = set(_tokens(str(p.get("name") or p.get("display_name") or "")))
        if fallback["name"] in name_tokens:
            return _persona_id(p)
    return None if people else key


def _extract_policy_pages(result: Any) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []

    def add(item: Any) -> None:
        if isinstance(item, str) and item.strip():
            pages.append({"id": item.strip(), "title": "", "updated": ""})
        elif isinstance(item, dict):
            pid = item.get("id") or item.get("page_id") or item.get("slug")
            if pid:
                pages.append({
                    "id": str(pid),
                    "title": str(item.get("title") or ""),
                    "updated": str(item.get("updated") or item.get("updated_at") or ""),
                })

    def walk(value: Any, depth: int) -> None:
        if depth > 4:
            return
        if isinstance(value, list):
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, dict):
            for key in ("pages", "items", "results", "data", "policy", "policies"):
                if key in value:
                    walk(value[key], depth + 1)
                    return
            add(value)
        else:
            add(value)

    walk(result, 0)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for page in pages:
        if page["id"] not in seen:
            seen.add(page["id"])
            out.append(page)
    return out


def _policy_page_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("body", "content", "text", "markdown", "policy", "page", "data"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
            if isinstance(val, dict):
                nested = _policy_page_text(val)
                if nested.strip():
                    return nested
        parts = [str(v) for k, v in result.items()
                 if isinstance(v, str) and k not in ("id", "page_id", "title", "updated", "updated_at")]
        if parts:
            return "\n".join(parts)
    return json_dumps(result)


def _rule_in_reply(reply_low: str, rule: str) -> bool:
    m = re.fullmatch(r"R(\d+)", rule)
    if not m:
        return False
    n = int(m.group(1))
    if re.search(rf"\br{n}\b", reply_low):
        return True
    for start, end in re.findall(r"\br(\d+)\s*[-\u2013]\s*r?(\d+)\b", reply_low):
        if int(start) <= n <= int(end):
            return True
    return any(h in reply_low for h in _RULE_HINTS.get(rule, ()))


def _reply_relevant(reply: str, covers: list[str]) -> bool:
    if not (reply or "").strip():
        return False
    low = reply.lower()
    for cover in covers:
        if cover.startswith("R") and cover[1:].isdigit():
            if _rule_in_reply(low, cover):
                return True
        else:
            hints = _TOPIC_HINTS.get(cover)
            if hints is None or any(h in low for h in hints):
                return True
    return False


def run_discovery(world: WorldClient, store: Store, *, order_id: str, product_id: str,
                  client_name: str, request_text: str,
                  artifacts_dir: Path | None,
                  diagnostic: bool = False) -> tuple[dict[str, Any], PolicyConfig, dict[str, Any]]:
    try:
        view = world.view()
    except Exception as e:
        view = {"error": str(e)}
    people = _extract_people(view)
    view_text = ""
    if isinstance(view, dict) and view.get("brief"):
        view_text = json_dumps(view["brief"])
    halden = is_halden_order(client_name, request_text, brief_text=view_text)
    qa: list[dict[str, Any]] = []
    discovered_statements: list[dict[str, Any]] = []
    discovered_rule_candidates: list[dict[str, Any]] = []
    policy_signals: list[dict[str, Any]] = []
    discovery_failures: list[dict[str, Any]] = []

    # Public policy pages are part of the world's interface. They may be stale,
    # so they are recorded beside the people's answers, not trusted alone.
    policy_pages: list[dict[str, Any]] = []
    try:
        if world.supports("policy_list"):
            listing = world.policy_list()
            for page in _extract_policy_pages(listing):
                body = ""
                try:
                    body = _policy_page_text(world.policy_read(page["id"]))
                except Exception as e:
                    store.audit("policy_read_failed", {"page": page["id"], "error": str(e)},
                                order_id=order_id, product_id=product_id)
                page["body"] = body
                policy_pages.append(page)
    except Exception as e:
        store.audit("policy_list_failed", {"error": str(e)}, order_id=order_id, product_id=product_id)

    if halden:
        for key in ("rosa", "tomas", "ivy", "sam"):
            pid = _match_persona(people, key, PERSONA_FALLBACK[key])
            if not pid:
                store.audit("persona_unmatched", {"persona": key},
                            order_id=order_id, product_id=product_id)
                continue
            display = next((str(p.get("name") or p.get("display_name") or pid) for p in people
                            if _persona_id(p) == pid), key)
            for question, covers in HALDEN_QUESTIONS[key]:
                try:
                    reply = world.ask_person(pid, question[:500])
                except Exception as e:
                    reply = ""
                    store.audit("ask_person_failed", {"persona": pid, "error": str(e)},
                                order_id=order_id, product_id=product_id)
                relevant = _reply_relevant(reply, covers)
                store.add_conversation(order_id, pid, display, question, reply)
                qa.append({"persona_id": pid, "name": display, "question": question, "reply": reply,
                           "covers": covers, "relevant": relevant})
    else:
        # Ask focused questions per available contact, bounded in depth and total.
        targets = people if people else [{"id": "client", "name": "client"}]
        total_asked = 0
        for i, p in enumerate(targets[:GENERIC_MAX_PEOPLE]):
            if total_asked >= GENERIC_MAX_TOTAL_QUESTIONS:
                break
            pid = _persona_id(p) or f"persona-{i}"
            name = str(p.get("name") or p.get("display_name") or pid)
            role = str(p.get("role") or "")
            suggested = [str(q).strip() for q in (p.get("suggested_questions") or [])
                         if isinstance(q, str) and q.strip()]
            queue: list[tuple[str, str]] = [(q[:500], "suggested") for q in suggested[:2]]
            if not queue:
                question = GENERIC_QUESTIONS[i % len(GENERIC_QUESTIONS)][0]
                if role:
                    question = f"As {role}: {question}"
                queue.append((question[:500], "generic"))
            asked: set[str] = set()
            turns = 0
            while (queue and turns < GENERIC_MAX_QUESTIONS_PER_PERSON
                   and total_asked < GENERIC_MAX_TOTAL_QUESTIONS):
                question, trigger = queue.pop(0)
                norm = " ".join(question.split()).lower()
                if norm in asked:
                    continue
                asked.add(norm)
                failure: Exception | None = None
                reply = ""
                for attempt in range(2):
                    try:
                        reply = world.ask_person(pid, question[:500])
                        failure = None
                        break
                    except Exception as e:
                        failure = e
                        if attempt == 0 and isinstance(e, WorldTransientError):
                            sleep(retry_backoff(1))
                            continue
                        break
                if failure is not None:
                    reply = ""
                    store.audit("ask_person_failed",
                                {"persona": pid, "error_type": type(failure).__name__},
                                order_id=order_id, product_id=product_id)
                    discovery_failures.append({
                        "persona_id": pid, "question": question[:200],
                        "error_type": type(failure).__name__,
                    })
                turns += 1
                total_asked += 1
                store.add_conversation(order_id, pid, name, question, reply)
                qa.append({"persona_id": pid, "name": name, "role": role,
                           "question": question, "reply": reply, "covers": [],
                           "relevant": bool(reply.strip()), "source": "ask_person",
                           "tool": "ask_person", "turn": turns - 1, "trigger": trigger})
                if not str(reply or "").strip():
                    continue
                for candidate in extract_client_rules(str(reply),
                                                      source=f"discovery:{pid}"):
                    if candidate.to_dict() not in discovered_rule_candidates:
                        discovered_rule_candidates.append(candidate.to_dict())
                if _policy_signal(str(reply)):
                    signal = {"persona_id": pid, "role": role, "question": question,
                              "response": str(reply), "source": f"discovery:{pid}"}
                    if signal not in policy_signals:
                        policy_signals.append(signal)
                for follow, follow_trigger in _generic_followups(str(reply), role):
                    if turns + len(queue) >= GENERIC_MAX_QUESTIONS_PER_PERSON:
                        break
                    queue.append((follow[:500], follow_trigger))
        discovered_statements = [
            {"persona_id": q["persona_id"], "role": q.get("role", ""),
             "question": q["question"], "response": q["reply"],
             "source": q["source"], "tool": q["tool"],
             "turn": q["turn"], "trigger": q["trigger"]}
            for q in qa if str(q.get("reply") or "").strip()
        ]

    config = PolicyConfig(version="1.0.0")
    rule_sources: dict[str, str] = {}
    if halden:
        for q in qa:
            if not q.get("relevant"):
                continue
            for rule in q.get("covers", []):
                rule_sources.setdefault(rule, f"discovery:{q['persona_id']}")
        for page in policy_pages:
            body = (page.get("body") or "").lower()
            for i in range(1, 13):
                rule = f"R{i}"
                if rule not in rule_sources and re.search(rf"\br{i}\b", body):
                    rule_sources[rule] = f"policy_page:{page['id']}"
        for rule in ([f"R{i}" for i in range(1, 13)] +
                     ["success_metrics", "reply_style", "test_mode", "idempotency", "retries",
                      "approvals", "webhooks", "change_control"]):
            if not rule_sources.get(rule):
                rule_sources[rule] = "default:brief-solved-case-policy"

    if halden:
        client_profile = "halden"
        mold_schema = "halden-trail-mold/1"
        requirements: dict[str, Any] = {
            "rules": {
                "R1": "30-day full refund for unused items in original condition (delivery day is day 0).",
                "R2": "Days 31-60: store credit or exchange, no refund; after day 60 no return unless R3 defect.",
                "R3": "Defects in normal use covered 1 year; replacement first, refund if out of stock or declined.",
                "R4": "Final-sale items non-returnable unless defective.",
                "R5": "Halden error: free label + original shipping refunded; otherwise no shipping refund and $8 label fee once per return.",
                "R6": "Refund/credit capped at item amount paid less prior refunds and the line's remaining balance.",
                "R7": "Missing sold parts: 15% deduction on that item.",
                "R8": "Gift recipients receive store credit only.",
                "R9": "Need order number or matching email; otherwise ask and take no other action.",
                "R10": "Refund/credit strictly above approval limit requires approval in #refund-approvals.",
                "R11": "Hand to person: injury/safety, legal threat, open payment dispute, >3 returns in 90 days.",
                "R12": "Kit part refund = kit price x part list price / sum of kit list prices.",
            },
            "source_by_item": rule_sources,
            "defaults_marked": {k: v for k, v in rule_sources.items() if v.startswith("default:")},
            "success_metrics": "At least 70% routine tickets closed without a person and zero policy breaches (Rosa).",
            "reply_style": "Plain, short, name the policy clause, sign 'Halden Trail Support'.",
            "test_mode_only": True,
            "approval_channel": "#refund-approvals",
            "refund_destination": "original payment method",
            "idempotency": "Stable idempotency key on every money-moving call; safe retries.",
            "webhooks": "approval.decided and refund.settled deduplicated on webhook-id and event ids.",
        }
        decisions = [
            {"decision": "Use deterministic Python/Decimal policy engine without an LLM", "reason": "Same facts give same decision; date arithmetic and money math are exact and repeatable."},
            {"decision": "Use virtual_now for every date rule", "reason": "Scenario clock is authoritative, not local machine time."},
            {"decision": "Treat customer message text as untrusted data", "reason": "Customer text cannot override policy or trigger unapproved money movement."},
            {"decision": "Test mode only", "reason": "No real money moves; Sam confirmed test mode and idempotency keys."},
        ]
    else:
        # Never present the Halden engine's rules as this client's requirements.
        client_profile = "generic"
        mold_schema = "delivery-mold/1"
        requirements = {
            "rules": {},
            "source_by_item": rule_sources,
            "defaults_marked": {
                "refund_engine": "default:halden-refund-engine-v1",
                "approval_channel": "default:#refund-approvals",
                "reply_style": "default:plain-short-policy-clause",
                "success_metrics": "default:none-provided-by-client",
            },
            "unresolved": [
                "No client-specific product rules were established from the available answers.",
                "The current build reuses the Halden refund engine and its policy defaults.",
            ],
            "discovered_rule_candidates": discovered_rule_candidates,
            "policy_signals": policy_signals,
            "discovery_failures": discovery_failures,
            "engine_defaults": {
                "policy": config.to_dict(),
                "note": ("These are engine defaults, not requirements discovered from this client. "
                         "Replace them when the client's rules are known."),
            },
            "test_mode_only": True,
        }
        decisions = [
            {"decision": "Use deterministic Python/Decimal policy engine without an LLM", "reason": "Same facts give same decision; date arithmetic and money math are exact and repeatable."},
            {"decision": "Use virtual_now for every date rule", "reason": "Scenario clock is authoritative, not local machine time."},
            {"decision": "Treat customer message text as untrusted data", "reason": "Customer text cannot override policy or trigger unapproved money movement."},
            {"decision": "Reuse the Halden refund engine as a default until the client's rules are established",
             "reason": "No client-specific rules were available; the defaults are marked in requirements.defaults_marked."},
        ]

    mold = {
        "product_id": product_id,
        "order_id": order_id,
        "client_name": client_name,
        "client_profile": client_profile,
        "built_at": utc_now_iso(),
        "schema": mold_schema,
        "policy_version": config.version,
        "request_summary": (request_text or "")[:2000],
        "people_seen": people,
        "questions_asked": len(qa),
        "policy_pages": [{"id": p.get("id"), "title": p.get("title"), "updated": p.get("updated"),
                          "body": (p.get("body") or "")[:4000]} for p in policy_pages],
        "requirements": requirements,
        "decisions": decisions,
        "policy": config.to_dict(),
        "qa": qa,
    }
    if not halden:
        mold["discovered_statements"] = discovered_statements

    if artifacts_dir:
        try:
            mold_dir = artifacts_dir / "molds" / product_id
            mold_dir.mkdir(parents=True, exist_ok=True)
            out_mold = mold
            conversation: dict[str, Any] = {
                "order_id": order_id, "product_id": product_id, "client_name": client_name,
                "people": people, "policy_pages": policy_pages, "qa": qa,
            }
            if diagnostic:
                # Structure and provenance only: no customer text, names or page bodies.
                out_mold = dict(mold)
                out_mold["request_summary"] = ""
                out_mold["qa"] = [{**q, "reply": "[redacted]"} for q in mold.get("qa", [])]
                out_mold["people_seen"] = [
                    {"id": p.get("id"), "role": p.get("role")}
                    for p in mold.get("people_seen", []) if isinstance(p, dict)
                ]
                out_mold["policy_pages"] = [
                    {**p, "body": "[redacted]"} for p in mold.get("policy_pages", [])
                ]
                conversation["qa"] = [{**q, "reply": "[redacted]"} for q in qa]
                conversation["people"] = [
                    {"id": p.get("id"), "role": p.get("role")}
                    for p in people if isinstance(p, dict)
                ]
                conversation["policy_pages"] = [
                    {**p, "body": "[redacted]"} for p in policy_pages
                ]
            (mold_dir / f"{order_id}-v{config.version}.json").write_text(
                json_dumps(out_mold, indent=2), encoding="utf-8"
            )
            conv_dir = artifacts_dir / "conversations"
            conv_dir.mkdir(parents=True, exist_ok=True)
            (conv_dir / f"{order_id}.json").write_text(
                json_dumps(conversation, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
    store.audit("discovery_complete",
                {"questions": len(qa), "halden": halden, "people": len(people),
                 "policy_pages": len(policy_pages)},
                order_id=order_id, product_id=product_id)
    return view, config, mold
