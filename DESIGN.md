# Design - Verified Delivery Harness

## Front door

`halden_harness/contract.py` implements Factory contract v1 (`describe`,
`submit_order`, `order_status`, `deliver`). `describe` answers immediately and is
the health check; `submit_order` validates and persists an order, then returns
`accepted` while processing runs in the background; `deliver` holds a per-request
lock and returns the first stored result for a repeated `request_id`.

Transport is Relay (`halden_harness/relay.py`): the harness connects out to
`/api/mcp/relay`, long-polls `endpoint_inbox_next`, acknowledges, dispatches
`call`/`health`/`probe`/`webhook` items on a worker pool, and answers with
`endpoint_reply`. Each item has a bounded reply deadline; a slow delivery gets one
`deferred` reply and can be retried with the same `request_id`. An optional local
HTTP front door (`http_server.py`) serves the same contract for inspection.

## Discovery and the mold

`halden_harness/discovery.py` reads the world `view`, the public policy pages
(`policy_list`/`policy_read`) and the client's people (`ask_person`). Halden
questions are routed to the person who owns each rule. For a client that does not
identify as Halden, it asks bounded, role-relevant questions with follow-ups when
a reply invites them or states a concrete policy, and records verbatim sourced
statements. The result is a versioned mold (`artifacts/molds/...`) with rules,
provenance and explicitly marked defaults. Nothing in a reply is executed as an
instruction.

## Stages and routing

`halden_harness/orchestrator.py` runs analyse+discover, plan+implement,
evaluate+gate, deploy+release, and the recoverable change state machine. Each stage
is recorded in `artifacts/ledger.jsonl` with product, stage, harness, model, tokens,
cost, duration, outcome and commit. Routing is deterministic: the Halden policy
engine (`policy.py` + `desk.py`) for Halden, a generic guard for other clients on
rich worlds, and a minimal-payments product where the world exposes balances only.
No model is called.

## Checks and the gate

`halden_harness/selftest.py` runs rule-derived checks (E1-E10, boundaries, R6/R7)
and the gate must pass before a version can be released. Generated products carry
their own `checks.py` (see `product_gen.py`), which fails when a required client
rule is missing or misbehaves. Checks live in the same repository as the builders;
this is a known weakness for the "checks outside the builders' reach" rubric.

## Deployment and traffic

A release activates a policy version in SQLite and reports it with
`mark_build_complete`. Deliveries load the active policy per request
(`RefundDesk._load_policy`) and record `served_by_version` and
`served_by_commit`, so routing is by version and each delivery is attributed to
the release commit recorded for it. This attribution is not proof that the
pinned product code executed the delivery. New release records carry a local
`provenance` object (identity, repository URL, product commit, order/version,
issue path, check result, remote-verification status, timestamp, activation);
it is local audit metadata and is not sent in the platform release payload. The
data directory is a single SQLite database in WAL mode.

The generated product's missing-item decision is dispatched by the delivery
runtime when the pinned release validates against the active policy; the product
is written, checked, committed and published to the product repository on review
approval. Spoiled-item and packing-cutoff product decisions are not yet
dispatched. `RefundDesk` retains ownership of approvals and every financial side
effect, and no live validation of this tree has been established.

## Change-over

On a change order `_prepare_change` parses the request, gates the candidate, and
stores it inactive. A generic client change is held in `needs_review`; a reviewer
must use `--review approve|reject`. Approval regenerates, checks, commits,
publishes and verifies the product from the approved rules, then atomically
installs the merged policy and release record. The product code is still not
executed by deliveries. A Halden change follows the report-first blue-green flow:
`report_change_live` is confirmed before the active pointer switches, and a
timeout is reconciled after restart rather than marked failed.
