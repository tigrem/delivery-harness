# Requirements & Test Report — Halden Trail Delivery Harness

## Test runs actually performed (local)

| Command | Result |
| --- | --- |
| `python -W ignore -m unittest discover -s tests -t .` | **114 tests, OK** (~156 s), Python exit code `0` |
| `python -W ignore -m unittest tests.test_contract_check -v` | **5 tests, OK** (~12 s) |
| `python -m halden_harness --check-config` (no `.env`/env vars) | Exit `2`; prints `"missing": ["SIMHOURS_RELAY_URL", "SIMHOURS_RELAY_KEY"]`, `"relay_key_configured": false`; no secret values printed |
| `python -m halden_harness` (no Relay config) | Exit `2` with a clear missing-configuration message; no secret values printed (covered by `test_check_config_cli`) |

The suite runs against local HTTP mock servers that speak the real MCP JSON-RPC
protocol, real `httpx` transport, real SQLite persistence, and real Standard Webhooks
signing/verification. **No live Sim Hours connection, platform contract check, or
Halden Trail run was performed** because no Sim Hours Relay URL/key was available in
this environment. PowerShell may display the native stderr dots in red while
`$LASTEXITCODE` remains `0`.

## Requirement coverage

| Requirement | Implementation | Automated coverage |
| --- | --- | --- |
| Factory contract v1 `describe` (≤5 s, health), `submit_order` (≤10 s, background, same `order_id` dedupe), `order_status`, `deliver` (same `request_id` returns first result; `handled`/`deferred`/`rejected`; summary ≤2,000 chars) | `halden_harness/contract.py`, `discovery.py`, `orchestrator.py` | `test_contract.py`: describe/health/probe, invalid requests, duplicate submit, repeat delivery, release version status; `test_relay_http.py`: HTTP MCP tool list/call |
| Relay transport: `/api/mcp/relay` with `Authorization: Bearer <relay key>`; `endpoint_inbox_next(wait_s 0–25)`; ack; kinds `call`/`health`/`webhook`/`probe`; `endpoint_reply(message_id, output ≤64 KiB | error)`; `run_webhook_send`; re-offer same `message_id` if unacked; ≤4 waiting polls | `halden_harness/relay.py`, `mcp_client.py` | `test_relay_protocol.py` (offer-until-ack, wait clamp, ack-before-reply, 64 KiB guard, error reply, auth failure redaction, `run_webhook_send`), `test_relay_http.py` (concurrent calls, object/string output schemas) |
| World tools/tokens: `view`, `ask_person` (≤500 chars, ≤60/order), `policy_list`/`policy_read`, `practice_reset`, `mark_build_complete`, `report_change_live`; schema-adaptive world calls with idempotency keys on every mutation | `halden_harness/world.py`, `discovery.py`, `orchestrator.py`, `desk.py` | `test_contract.py` (discovery asks all 4 people; release record omits `webhook_url`; practice reset once), `test_discovery.py` (persona routing, policy pages, relevance, rule sourcing), `test_order_lookup.py` (documented order shape without echoed id, nested envelopes, find-orders ids, cents conversion, field mapping), `test_relay_http.py` (custom world property names: `key`, `refund_amount`, `new_status`, `person`, etc.) |
| Policy v1 R1–R12, Decimal cents, `virtual_now` clock, E1–E10 expected outcomes | `halden_harness/policy.py`, `analysis.py`, `desk.py` | `test_policy.py` (rule/boundary tests, E1–E10, prompt-injection resistance), `test_scenario.py` (`test_e1_to_e10_original_policy` asserts exact refunds/credits/offers, statuses, replies, handoffs), `test_contract.py` (E1, E2, E5, out-of-stock defect) |
| Change order: Nov 15–Dec 31 deliveries get 45-day full refund; others 30; late-return credit +10% after label fee; approval limit $150; report-first blue-green switch + `report_change_live`; only tickets after change affected; recoverable report reconciliation | `halden_harness/policy.py` (`apply_change_request`), `orchestrator.py` (change state machine), `store.py` (`change_orders`) | `test_scenario.py` (`test_change_order_live_and_post_change_policy`: before/after $172 approval, E3-like $167.20 offer, accepted credit approval, holiday boundary, live report, release artifact; concurrent changes serialized), `test_change_recovery.py` (success, definite rejection, timeout before send, timeout after platform may have applied, restart reconciliation, no duplicate activation/release, delivery while pending), `test_relay_protocol.py` (unrecognised change text still safely bumps version) |
| Approvals strictly above limit in `#refund-approvals`; `approval.decided` approved/rejected; external approval-id persistence and unique summary correlation; duplicate and out-of-order events; no unsafe money moves | `desk.py` (`_extract_approval_id`, `_request_approval`, `_correlate_approval`, `process_webhook`, `_finalize_money`), `store.py` (local action ledger + approval states + external-id lookup) | `test_contract.py` (deferred $412, approval pays once, duplicate same/new webhook-id, rejected pays nothing, late approve after reject ignored, ID extraction shapes, minor-unit amount, unique correlation, ambiguous/unmatched no money, retry-limit unresolved), `test_resilience.py` (duplicate approval after restart pays once), `test_scenario.py` (approval then refund, post-change approvals) |
| Webhooks: Standard Webhooks HMAC-SHA256 v1, timestamp ≤5 min, webhook-id + event-id dedupe, 2xx <10 s, `refund.settled` informational, retries safe | `halden_harness/webhook.py`, `http_server.py`, `orchestrator.py`, `store.py` | `test_webhook.py` (sign/verify, wrong key, stale/future timestamp, malformed headers, logical keys), `test_relay_http.py` (signed endpoint 401 on bad sig/stale ts, 200 <10 s, replay dedupe, refund settled path), `test_resilience.py` (unknown events audited/ignored; unknown approval briefly deferred for race safety) |
| Outage/transient retries and crash safety; persistent DB/artifacts; resume; local exactly-once ledger; kill switch (test-mode-only, no real money) | `desk.py` (`_do_action`, pending retry tasks), `orchestrator.py`, `store.py`, `__main__.py` | `test_contract.py` (503 retries then success, restart preserves dedupe/policy), `test_resilience.py` (restart between deferred delivery and approval webhook), `test_relay_protocol.py` (outage defers then retry finishes once, duplicate request_id still returns first result) |
| Customer text treated as untrusted data; secrets not printed/committed; `.env`/data/artifacts gitignored; README, `.env.example`, requirements | `analysis.py`, `util.py` (`redact`), `.gitignore`, `.env.example`, `requirements.txt`, `README.md` | `test_policy.py::test_prompt_injection_does_not_override_policy`; `test_relay_protocol.py` auth error redaction; `test_relay_http.py` check-config never echoes key; local secret scan and `git status` reviewed |

## Failed contract-check run debug (run `01a27c4f-128c-75a3-b9a0-cbe5562966f3`)

Investigated from local artifacts/DB only; no new live run, credential change, commit,
or push was made.

- **CK-1 / CK-1-repeat / CK-2 treated as missing-order information (R9).** The
  contract-check world returned its tools inside a `{"ok", "data", "error", "grade"}`
  envelope and exposed `payments_get(order_id)` instead of the Halden world's
  `payments_get_order` / `payments_find_orders`. `WorldClient` returned the envelope
  raw and the desk failed both lookup calls, leaving `order = None` despite the payload
  containing `order_id`. R9 then replied and called `helpdesk_set_status` with
  `waiting_on_customer`, but the actual tool enum is `open|pending|solved|closed`, so
  the world rejected the case with `invalid_args`. CK-1-repeat was deduped by
  `request_id` (expected first-result behavior).
  - Fixed in `halden_harness/world.py` and `halden_harness/desk.py`: unwrap world
    envelopes and raise classified world errors; map canonical payment/tool names to
    the tools actually exposed by the world; adapt strict schemas (integer minor-unit
    money, maxLengths, enum statuses); add a minimal-balance path for `payments_get`
    worlds that applies the ticket's explicit refund/credit request, caps at remaining
    balance, keeps approval/safety behavior, and does not fabricate Halden-only order
    dates/lines. An unknown order id supplied in the request is reported as not found
    rather than R9/missing order information.
- **`check-change-1` timeout / no local delivery row.** The failed run's
  `check-order_id` used an unvalidated placeholder `mcp_url`, failed, and its change
  order then blocked for 30 s waiting for a live policy before failing. Change-order
  handling now fails promptly when the initial order already failed. `RelayRunner` now
  bounds per-item handling (`item_timeout`, default 10 s), replies once per
  `message_id`, and returns a `deferred` contract response before a slow handler can
  miss the delivery deadline (retry with the same `request_id` retrieves the stored
  result). Ack failures are audited but no longer drop the item.
- **Discovery asked nonexistent persona `client`.** `view` was also envelope-wrapped,
  so personas were not extracted and discovery fell back to `client`; the real world
  only had persona `sam`. `WorldClient.view()` unwrapping plus discovery extraction of
  `personas`/`display_name` now asks the actual persona.
- **Release sequence / release shape.** `mark_build_complete` and
  `report_change_live` responses are unwrapped and nested `release` fields merged so
  the recorded `seq` and version are correct.
- **Test isolation.** `config.load_settings` now honors an optional
  `HARNESS_ENV_FILE` override; the CLI config test points it at a nonexistent file so
  a developer's local `.env` cannot weaken the missing-config assertion.
- **Concurrent change orders reported the same version live.** Two change orders
  submitted together for one product both read base `1.0.0`, both built `1.1.0` and
  both reported `1.1.0` live with different release `seq` values. Change processing is
  now serialized per product, so the second change builds on the first (`1.2.0`).
  Regression: `test_scenario.py::test_concurrent_change_orders_are_serialized_per_product`.
- **Regressions added:** `tests/test_contract_check.py` uses a strict-schema mock
  contract-check world with `ok`/`data` envelopes and validates every outgoing tool
  call against the real schemas for CK-1, CK-1-repeat (same result, no side effects),
  CK-2, scheduled job, change order + post-change delivery, refund capping, credit
  capability mapping, order-id parsing, unknown-order response, prompt change failure,
  and Relay per-item timeout/reply-once behavior.

## Halden Trail graded run debug (score 57)

Investigated from the run's local SQLite/artifacts; no new live run was started.

- **Outcome 3/41: valid order numbers treated as unknown.** The delivery log shows
  `TK-101`…`TK-140` (and their repeats) answered "Could not find order HO-…"; the only
  correct-looking case was `TK-106`, which has no order number and correctly followed
  R9. The replay calls `payments_get_order(HO-101)` and then
  `payments_find_orders(HO-101)`. Root causes: the order object was required to echo
  the order id, and `payments_find_orders` results were treated as order objects even
  though the tool is documented to return **ids**. Fixed in
  `desk.resolve_order_identity` / `_extract_order_candidates` / `_extract_order_ids`:
  a successful lookup by order id is accepted when the payload is order-like even
  without an echoed id, envelopes are unwrapped recursively, and id-only search
  results are resolved with `payments_get_order`.
- **Amounts are cents in the Halden world.** `payments_get_order` documents
  "Amounts in cents". `normalize_order` now converts minor units only when the world's
  own tool description says so, and also maps `dispute_open`, the `SHIP` shipping line,
  the line `remaining` balance into the R6 cap, extra kit-part keys, and a string
  `customer` id.
- **Approval channel.** Sam's recorded answer says the team chat tools take the
  channel without `#`. Calls now use `refund-approvals`; customer-facing text still
  says `#refund-approvals`.
- **Store credit customer.** `payments_credit` requires the customer id; it is now
  carried from the ticket/order through the decision context instead of falling back
  to the email.
- **Discovery 65.** Persona matching routed finance questions to Rosa because `tom`
  is a substring of `customer`; matching is now exact id, then role tokens, then whole
  name token. Discovery also reads `policy_list`/`policy_read` (they were never used),
  asks each rule's owner, and marks clearly irrelevant answers instead of counting
  them as disclosed.
- **Change 0/2.** Change processing itself succeeded: `change_orders` is `confirmed`,
  `report_change_live` returned seq 249, release `1.1.0` is active, and the order is
  `live`. The post-change deliveries were among the order-lookup failures, so this is
  consistent with wrong refund outcomes downstream rather than a change-processing
  failure.

## Final Sim Hours run ticket-reading debug (`01a27e86`)

- 27 deliveries were answered with "Ticket text unavailable; handed to a person".
  28 deliveries were handled in total, including the contract-check
  `check-request_id`; 15 were deferred on transient world errors, and no
  `helpdesk_get_ticket_failed` audit exists during the shift. The 14 `run_ended`
  failures were retries after the run had already closed.
- `helpdesk_get_ticket` returned a dict every time (no `helpdesk_get_ticket_unexpected`
  audit), but `extract_ticket` could not find the customer text inside it. Raw world
  responses are not stored locally, so the exact nesting is unproven.
- The parser now unwraps `result`, `response`, `payload` and `tickets[0]` in addition to
  `ticket`/`data`/`request`, drops consumed wrappers so they cannot shadow sibling
  containers, prefers explicit text keys, and a nested-response delivery test verifies
  that a valid wrapped ticket is processed instead of handed off.

## Notes / limitations

- This implementation is deterministic Python plus `httpx`; no LLM/model is called.
- The live Relay URL/key, the platform's **Check health**, **Check contract**, and the
  Halden Trail scenario remain platform actions for the user (see handoff).
- Optional local HTTP mode (`--transport https`) is included for inspection/tests and
  verifies signed inbound webhooks; it is not the public HTTPS transport used for the
  Sim Hours run. The run uses Relay.
- Change orders are reported to the platform **before** the new policy is activated. A
  timeout leaves the order `deploying` with the last confirmed policy serving; it is not
  marked failed. The persisted `change_orders` row (target version, commit SHA,
  endpoints, config, parsed change, attempts, seq) is reconciled after restart with the
  same target version, so versions never advance spuriously.
- The Factory contract exposes no query for a report's outcome. External exactly-once
  reporting is therefore **not guaranteed**: if a report reached Sim Hours but its
  response was lost, the restart reconciliation may send it again. Locally there is
  still one active policy and one release row per version, and a definitive rejection
  leaves the base policy active. Automatic attempts are capped at 5; after that the
  change stays pending for inspection rather than being activated blindly.
- The Relay reply-once guard is per process. After a restart, a re-offered item is
  protected by the persisted `request_id` delivery result and world idempotency keys
  rather than by the in-memory `message_id` set.
- Relay diagnostics: a non-empty unrecognized inbox payload is an error rather than an
  empty inbox; id-less items and `ContractValidationError` rejections are audited
  (routing metadata only, never payload values); network/DNS poll failures are audited
  and print a throttled redacted warning to stderr while retrying continues.
- Approval decisions are matched by the external approval id when it can be extracted.
  If it cannot, the local record keeps a composite id and audits
  `approval_external_id_missing`; incoming events are correlated only by an exact stored
  summary plus a normalized amount (major or documented minor units) and only when
  exactly one approval matches. Ambiguous or unmatched events move no money, and
  webhooks still unresolved after the retry limit are marked `unresolved` with an
  explicit audit instead of being treated as processed successfully. External
  `report`-style exactly-once is not claimed for a later re-report of the same
  approval id, but the financial action ledger prevents duplicate refunds.
- `submit_order` idempotency is scoped to one run's data directory. A same-run retry
  returns the first response; a cross-run `order_id` collision returns
  `accepted: false` and audits `submit_order_cross_run_collision` with run ids only,
  leaving the original order untouched. Use a fresh `HARNESS_DATA_DIR` per run.
- The graded run keeps no raw world tool responses locally. The order fixes therefore
  accept both echoed and non-echoed ids and both major/minor amount shapes, choosing
  minor units only when the world's own tool description says cents; they do not rely
  on one guessed response format.
- A ticket whose text cannot be read from the help desk is handed to a person with no
  money movement, and an unparseable customer-return history is never treated as zero
  returns: it is audited and handed to a person. Both avoid silently disabling R3/R9/R11
  checks.
- The brief defines R7 (15% missing-parts deduction) and R12 (kit-part proportional
  share) separately but does not say how they combine when a returned kit part is also
  missing parts. The code currently computes the R12 share and then applies R7 to that
  share. That interaction is unverified and deliberately has no regression test; confirm
  it with the client before treating it as policy.
- No git commit or push was made; all source, tests, and docs are in the working tree.
