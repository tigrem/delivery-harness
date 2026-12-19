# Claims

Each claim cites the file(s) that back it. Gaps are listed in the same entry.

## Claims

1. **Factory contract v1 and Relay are implemented.**
   Backing: `halden_harness/contract.py`, `halden_harness/relay.py`,
   `tests/test_relay_protocol.py`, `tests/test_contract.py`.

2. **Repeated requests are idempotent.**
   Backing: `contract.py` (`submit_order` by `order_id`, `deliver` by `request_id`),
   `desk.py` (`_do_action`, `financial_claims` ledger), `tests/test_money_context.py`.
   Gap: idempotency is per action type and the legacy ledger has no currency column.

3. **Approval settlement validates the stored request context.**
   Backing: `desk.py` (`_approval_settlement_error`, `process_webhook`),
   `tests/test_approval_settlement.py`, `tests/test_approval_correlation.py`.
   Gap: the real `approval.decided` payload shape is unverified.

4. **Client rules are reviewed before activation.**
   Backing: `halden_harness/review.py`, `orchestrator.py` (`_prepare_change`,
   `_advance_change`), `tests/test_change_review.py`,
   `tests/test_change_review_workflow.py`.
   Gap: approval installs rules on the existing policy and records
   `product_update: pending`; the product version is not regenerated.

5. **The missing-item approval rule is enforced when installed.**
   Backing: `policy.py` (`ClientRule`, `extract_client_rules`), `desk.py`
   (`_handle_missing_item`, `_request_approval`), `tests/test_missing_item_rule.py`.
   Gap: it is not active in any recorded run, the live channel format is unverified,
   and it never establishes refund eligibility.

6. **Spoiled-item claims are handed off when photo evidence cannot be verified.**
   Backing: `desk.py` (`_handle_spoiled_item`), `tests/test_missing_item_rule.py`.
   Gap: no photo/attachment tool exists, so the card-refund-on-photo rule is not
   implemented or validated.

7. **The packing-cutoff request is recorded but not applied.**
   Backing: `policy.py` (`_extract_packing_cutoff_rule`), `orchestrator.py`
   (`change_capability_missing`), `tests/test_missing_item_rule.py`.
   Gap: no documented schedule-write tool exists; a person must apply it.

8. **Box-desk actions use documented world tools.**
   Backing: `world.py` (subscription/address/kitchen bindings), `desk.py`
   (`_handle_box_actions`), `tests/test_box_desk.py`.
   Gap: no documented tool maps an order to a subscription id, so most real requests
   will ask for the id; tested with fake world clients only.

9. **Product repositories and commits are generated when configured; one Larkspur product repository has been published.**
   Backing: `product_gen.py`, `product_repo.py`, `product_provider.py`,
   `orchestrator.py`, `tests/test_product_workflow.py`.
   Verified externally (by the operator on GitHub, not from this environment):
   `https://github.com/tigrem/Larkspur_Pantry` (private, `main`) at commit
   `c9e2d9faaad4aa0009d65720af19292e173f0df9` for version 1.0.0.
   Gap: that commit is not proven to be the commit used in either historical Sim Hours
   run; hosted creation and push are not exercised by local tests; pinned dispatch covers
   missing-item decisions only (spoiled-item and packing-cutoff decisions are not wired);
   `RefundDesk` still owns approvals and all financial side effects; and no live
   validation of the current tree exists.

10. **Diagnostic mode is fail-closed and redacted.**
    Backing: `world.py` (`_call` allowlist), `store.py` (diagnostic redaction),
    `tests/test_diagnostic_mode.py`.
    Gap: diagnostic evidence cannot support business-outcome claims.

## Known gaps

- Pinned product dispatch is integrated for missing-item decisions only; spoiled-item and packing-cutoff product decisions remain unwired, and `RefundDesk` retains ownership of approvals and financial side effects. Release approval regenerates, checks, publishes and atomically activates the matching product version, but no live run has validated this tree, and the historical Larkspur results predate the integration.
- The historical release rows cite harness commits. A separate Larkspur Pantry product
  repository exists (`https://github.com/tigrem/Larkspur_Pantry`, commit
  `c9e2d9faaad4aa0009d65720af19292e173f0df9`, verified on GitHub by the operator), but it
  is not attributed to either historical Sim Hours run without evidence.
- **The Halden Trail product repository is missing**; only the Larkspur Pantry repository
  has been published.
- **GitHub issues were not created.** Issue records exist only as local Markdown files in
  the product repository (`issues/<order>-v<version>.md`).
- Larkspur's rules were never active in a live run; the recorded run predates them.
- Photo verification, packing-cutoff writes and approval/webhook payload formats are
  unvalidated against the platform.
- The real helpdesk ticket response shape and order-to-subscription mapping are unknown.
- The external scores (55 for `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2`; 57 with 17/42
  outcomes and 1/7 discovery for `01a28e5c-2b9b-77b1-8ea7-fddc069d8c7b`) come from the
  Sim Hours debriefs, not the repository.
- Run marking is a platform action.
- Checks live in the same repository as the builders.
- A stale background harness process wrote poll-error audit rows into the historical
  Larkspur run database before it was stopped; that database is not certified
  byte-identical to its state at run close.

## Note to the client

The harness is safe to operate (test mode only, idempotent side effects, approvals
validated before money moves), but it has not been validated against a real Larkspur
scenario with its rules active. Before relying on it, run it in your environment with a
configured product repository root/remote, review and activate the client rules, and
check the live approval channel and webhook shapes. Treat the generated product as a
checked rule artifact, not the serving application, until it is wired to delivery.
