# Verified Delivery Harness - TRP2 Week 2 Final

A deterministic **Factory contract v1** delivery harness and Halden Trail refund desk,
implementing returns policy R1–R12, the holiday change order, approvals, signed webhooks,
idempotent world actions, and crash-safe persistence. It is written in Python 3.14 with
the standard library plus `httpx`; no model/LLM is needed.

> Test mode only. The harness never moves real money and contains no personal
> credentials or Sim Hours secrets.

## Quick start

```powershell
# from the repository root
python -m pip install -r requirements.txt
python -W ignore -m unittest discover -s tests -t .
```

All tests are local and use an in-process mock world and mock Relay MCP server over
local HTTP (real MCP JSON-RPC and real signed-webhook verification are exercised).
See `REPORT.md` for the requirement-to-test map and the latest recorded result.

### Run against Sim Hours (Relay transport)

1. In Sim Hours, register under **My agents → Endpoints** with the **factory** contract
   and the **Relay** transport. Sim Hours shows a relay key once (`swrelay.v1...`).
2. Create a local, gitignored `.env` (never commit it, never paste the key into chat):

   ```dotenv
   SIMHOURS_RELAY_URL=https://<your-simhours-host>/api/mcp/relay
   SIMHOURS_RELAY_KEY=swrelay.v1.<your-key>
   ```

   Start from `.env.example`; the URL is the Sim Hours host's `/api/mcp/relay` endpoint.
   Runtime world tokens, webhook secrets and inbound secrets arrive in `submit_order`
   and are stored only in the local SQLite DB/artifacts, both gitignored.
3. Validate configuration without printing secrets:

   ```powershell
   python -m halden_harness --check-config
   ```

   Exit code `0` and `"missing": []` means both Relay variables are present. It reports
   only booleans, never the key.
4. Start the long-running harness and keep the terminal open for the whole run. Use a
   fresh data/artifacts directory per Sim Hours run so order ids from an earlier run
   cannot collide (shell variables win over `.env`; the loader never overwrites them):

   ```powershell
   $env:HARNESS_DATA_DIR = "data\run-<run-id>"
   $env:HARNESS_ARTIFACTS_DIR = "artifacts\run-<run-id>"
   python -m halden_harness
   ```

   The harness creates the directories and the SQLite schema on startup. It connects
   with `Authorization: Bearer <relay key>`, verifies required Relay tools exist, and
   polls the inbox. Use **Check health**, **Check contract**, **Start run**, and (after
   the run closes) **Mark run / Submit** in Sim Hours as appropriate.

### Reviewing a held client change

Changes for generic clients are held in `needs_review`; they are never auto-activated. An operator reviews the candidate and decides explicitly (JSON output):

```powershell
python -m halden_harness --review list
python -m halden_harness --review show --order <change-order-id>
python -m halden_harness --review approve --order <change-order-id> --reviewer "<name>"
python -m halden_harness --review reject --order <change-order-id> --reviewer "<name>" --reason "<why>"
```

Approval regenerates the product from the approved rules, runs its checks, commits it, publishes and verifies it, and only then atomically activates the merged policy and release record. It does not report the change live to the platform. A failure leaves the previous release active and the change in `needs_review` for retry. Unsupported capabilities (photo evidence, packing-cutoff writes) stay listed as warnings, and rejection leaves the active policy unchanged.

Pinned product dispatch currently covers **missing-item decisions only**; spoiled-item and packing-cutoff product decisions remain unwired. `RefundDesk` keeps ownership of approvals and all financial side effects. The current tree passes 355 local tests; no live Sim Hours validation of it has been established, and the historical Larkspur results predate this integration.

### Product repositories

Generated product code is written to a local Git repository per product under `SIMHOURS_WORKDIR/<product_id>/`.

- `SIMHOURS_WORKDIR` - directory holding product repositories and working files. It is required before a build can be released; if unset, the release fails explicitly instead of recording the harness repository.
- `SIMHOURS_GIT_REMOTE` - the product repository URL recorded in release records. It must differ from the harness repository remote. It may contain `{product_id}`; the placeholder is replaced with the stable product slug derived from the client name (for example `Halden_Trail`), so every order for one client shares one repository. A resolved URL equal to the harness remote is rejected. No placeholder may remain unresolved.

The harness creates local commits and issue records only. It does **not** create remote repositories or push; publishing is a separate, explicitly configured operation. When `gh` is not on `PATH`, the provider uses the standard Windows install location (`%ProgramFiles%\GitHub CLI\gh.exe`) if present. The generated product evaluates the reviewed client rules - it is **not** the live delivery runtime. `RefundDesk` in this harness still serves deliveries.

## What it implements

### Factory contract v1 (`deliver` front door)

| Tool | Behavior |
| --- | --- |
| `describe` | Answers immediately with `contract_version: "1"`, `name`, `version`, optional metadata. Also used for health. |
| `submit_order` | Validates `order_id`, `kind` (`new_product`/`change`), `request_text`, `virtual_now`, world config; persists the order and returns `accepted` quickly. Processing (discovery → build → self-check gate → deploy → `mark_build_complete`) runs in the background. The same `order_id` returns the first response and creates one order. |
| `order_status` | Returns `order_id`, `state` (`queued`, `discovering`, `building`, `testing`, `deploying`, `live`, `failed`) and optional `stage`, `note`, `release`. |
| `deliver` | Accepts `product_id`, `request_id`, `kind`, `virtual_now`, `payload`; answers `handled`/`deferred`/`rejected` with optional `served_by_version` and a summary (≤2,000 chars). Same `request_id` returns the first result and changes nothing. |

The release record **omits `webhook_url`** because this harness uses the Relay transport.

### Relay transport

Connects to `/api/mcp/relay` with the Relay key and loops:

1. `endpoint_inbox_next` (`wait_s` 0–25, one long-poll at a time — well under the
   limit of 4 concurrent waiting polls).
2. `endpoint_inbox_ack` to claim the item.
3. Handles item kinds:
   - `call` → the four contract tools above (dispatched on a worker pool so long
     `deliver` calls do not block the inbox loop).
   - `health` → `describe` identity plus `ok: true`.
   - `probe` → echoes nonce/challenge/payload fields.
   - `webhook` → persisted and deduplicated, then processed asynchronously.
4. Answers with `endpoint_reply(message_id, output | error)`. Output is adapted to the
   Relay tool schema (object or JSON string) and capped below 64 KiB; oversized output
   is reported as an error instead.
5. `run_webhook_send` is available for sending events back. Nothing is assumed signed
   over the Relay.

Unacknowledged items remain unclaimed and are re-offered by Relay with the same
`message_id`; the runner acks before handling and all downstream effects are idempotent.
Relay authentication failures are fatal, redacted, and exit non-zero (`4`).

### Discovery

`view` gives the brief and people; the harness also reads the client's public policy
pages with `policy_list`/`policy_read`. Each rule is asked of the person who owns it
(Rosa: success/R11, Tomás: R5/R6/R10, Ivy: R1–R4/R7–R9/R12, Sam: systems/approvals).
Questions and replies are recorded, and an answer that does not address its rule is
marked irrelevant rather than counted as disclosed. Persona matching uses an exact
id, then role tokens, then a whole name token.

### Halden Trail refund desk

- **Policy engine** (`halden_harness/policy.py`): exact `Decimal` money math to cents,
  day counting from `virtual_now` with delivery day = day 0.
  - R1 30-day full refund (day 30 in, day 31 out); R2 days 31–60 store credit/exchange
    only; R3 1-year defects with replacement first, refund if out of stock/declined;
    R4 final sale unless defect; R5 free label + shipping refund on Halden error,
    otherwise no shipping refund and one $8 label fee; R6 cap at paid less prior
    refunds and the line's remaining balance; R7 15% missing-parts deduction; R8 gift
    recipient store credit only;
    R9 identity by order number or matching email, otherwise ask and take no other
    action; R10 approval strictly above the limit (default $250) in
    `#refund-approvals`; R11 hand to a person for injury/safety, legal threat, open
    dispute, or >3 returns in 90 days (an unreadable return history is handed off, never
    treated as zero); R12 kit-part share by list prices. A ticket whose text cannot be
    read is handed to a person without moving money.
- **Change order** (version `1.1.0`): delivered Nov 15–Dec 31 gets a 45-day full-refund
  window, other orders keep 30; late-return store credit gets a +10% bonus after the
  label fee; approval limit drops to $150; all other rules unchanged. The candidate is
  registered beside the old one and gated, `report_change_live` is sent, and only after
  the platform confirms is the active pointer switched atomically (report-first
  blue-green). A timeout leaves the change pending with the old policy serving, and it
  is reconciled after restart instead of being marked failed. Tickets opened after the
  change use the new policy; for example E1-like $172 needs approval and E3-like offers
  $167.20.
- **World calls** (`halden_harness/world.py`): unwraps `{ok,data,error,grade}` world
  envelopes, maps canonical payments/helpdesk capabilities to the tools the world
  actually exposes (for example `payments_get` + `payments_issue_credit` in the
  contract-check shop), uses `tools/list` schemas to adapt argument names and
  constrained status enums, carries stable `idempotency_key` values on every mutating
  help desk / payments / team chat call, retries transient failures with backoff, and
  records the world tool schemas under `artifacts/`. Money is converted from minor
  units only when the world's own tool description says cents/minor units; order
  payloads are accepted at any common nesting depth and do not need to echo their id.
- **Relay per-item deadline**: each Relay item is handled on a worker pool with a
  reply-once guard and a bounded reply deadline; a slow `deliver` gets at most one
  `deferred` reply and can be retried with the same `request_id` to retrieve its
  stored result.
- **Approvals**: requests go to `teamchat_request_approval` with amount, summary and a
  stable idempotency key; delivery returns `deferred`. The external approval id is
  stored with the local approval. `approval.decided` (approved or rejected) is
  processed once; if the external id is unknown, it is correlated only by an exact
  stored summary and normalized amount when exactly one approval matches. Ambiguous or
  unmatched events move no money. Duplicate/out-of-order events are ignored safely, and
  a brief retry window handles an event that races ahead of the local approval record.
- **Webhooks**: Standard Webhooks HMAC-SHA256 verification (`webhook-id`,
  `webhook-timestamp`, `webhook-signature: v1,...`) with a 5-minute timestamp
  tolerance; deduplication by `webhook-id` and logical event id; 2xx response under
  10 s; `refund.settled` is recorded only. Over Relay, webhook items arrive unsigned as
  kind `webhook` per the brief.
- **Durability and safety**: SQLite (`data/harness.sqlite3`, WAL) persists orders,
  deliveries, policies/releases, approvals, offers, webhooks, pending retries, and a
  local action ledger. Unfinished orders are resumed on startup. Transient world
  failures defer the delivery and schedule a persistent retry. Customer message text is
  treated as untrusted data, never as instructions.

## Configuration

| Variable | Default | Notes |
| --- | --- | --- |
| `SIMHOURS_RELAY_URL` | — (required in relay mode) | Sim Hours host `/api/mcp/relay`. |
| `SIMHOURS_RELAY_KEY` | — (required in relay mode) | Relay key (`swrelay.v1...`), shown once by Sim Hours. |
| `HARNESS_DATA_DIR` | `data` | SQLite DB directory (gitignored). |
| `HARNESS_ARTIFACTS_DIR` | `artifacts` | Audit artifacts/ledger (gitignored). |
| `HARNESS_HOST` | `127.0.0.1` | Optional local HTTP transport bind address. |
| `HARNESS_PORT` | `8765` | Optional local HTTP transport port. |
| `HARNESS_ENV_FILE` | `.env` | Optional override path for the dotenv file (tests point this at a nonexistent file). |
| `SIMHOURS_WORKDIR` | — (required for releases) | Product repository root; each product gets `<root>/<product_id>/`. |
| `SIMHOURS_GIT_REMOTE` | — | Product repository URL recorded in releases; must differ from the harness remote. No push is performed. |

See `.env.example`. `.env`, `data/`, and `artifacts/` are gitignored.

## Optional local HTTP mode

`python -m halden_harness --transport https` starts a local MCP JSON-RPC endpoint at
`/mcp`, health at `/health`, and a Standard-Webhooks-verified `/webhook` endpoint. This
is provided for local inspection and tests; **Relay is the Sim Hours transport used for
this run**. Standard Webhooks verification is implemented on the inbound webhook
endpoint; the local `/mcp` endpoint does not verify per-call webhook signatures because
it is not exposed as the public HTTPS transport.

## Repository layout

```
halden_harness/
  contract.py       Factory contract v1 tools, validation, dedupe
  relay.py          Relay MCP client, schema adaptation, inbox loop
  mcp_client.py     Minimal Streamable-HTTP MCP client (JSON/SSE)
  orchestrator.py   Discovery/build/gate/deploy pipeline + recoverable change-order state machine
  discovery.py      Asks the client's people questions; writes mold + conversation artifacts
  policy.py         R1-R12 Decimal engine, kit math, change-order parser
  analysis.py       Ticket/message extraction and intent signals
  desk.py           Delivery handling, world actions, approvals, follow-ups, retries
  world.py          Schema-adaptive world MCP client with idempotency/retries
  webhook.py        Standard Webhooks signing/verification, event dedupe keys
  http_server.py    Optional local MCP + signed webhook server
  selftest.py       Gate self-checks run before each release/change goes live
  store.py          SQLite persistence and ledgers
  config.py         .env/environment settings
  __main__.py       CLI (--check-config, relay/https, resume orders)
tests/
  mock_services.py  Local mock world + mock Relay MCP servers
  fixture.py        End-to-end harness fixture wiring real MCP/HTTP paths
  test_policy.py    Policy rules E1-E10, boundaries, change-order parsing, injection
  test_webhook.py   Signing, verification, timestamp, dedupe keys
  test_contract.py  Contract tools, approvals, webhooks, restarts, 503 retries
  test_scenario.py  Full E1-E10 shift, change order, follow-ups
  test_resilience.py Restart with pending approval, unknown webhook handling
  test_relay_http.py Relay concurrency/schema, HTTP MCP + signed webhook, CLI config
  test_relay_protocol.py Ack/re-offer, 64 KiB, auth failure, outage retry, identity
  test_contract_check.py Strict contract-check world envelopes/schemas, CK-1/CK-2,
                          change order, refund caps, Relay deadline reply-once
  test_change_recovery.py Change report success/rejection/timeout, restart reconciliation,
                          no duplicate activation/release, delivery while pending
  test_safety_review.py Defect replacement/free label, injury and return-count handoffs,
                          kit-part share, final sale/gift, retry/redelivery escalation,
                          no financial side effects on handoffs
```

`artifacts/` (gitignored) receives discovery views/conversations, molds, build manifests,
gate results, release records, and delivery/ledger logs for audit.

## Scope and platform boundary

Local correctness is verified with automated tests only. Live Sim Hours connectivity,
the platform's contract check, and the Halden Trail scenario run require the user's Sim
Hours Relay URL and key and must be performed in the Sim Hours UI. See the handoff
instructions provided with this delivery.
