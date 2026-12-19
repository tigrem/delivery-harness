# Results

All figures below are either from local artifacts/tests or the external Sim Hours debrief.
They are labelled.

## Local automated tests (local evidence)

- Command: `python -W ignore -m unittest discover -s tests -t .`
- Last full run: **355 tests, OK**, 526.200 s. After the final publishing-provenance fixes the
  focused product/change-review/runtime set was rerun: **58 tests, OK**, 145.031 s. A full
  rerun on the final tree was not performed.
- No model is called by the harness; local tests use mock worlds and a mock Relay over
  local HTTP.

## Stage time and cost (local artifacts)

The ledger records each stage with `duration_s`, `tokens`, `cost_usd` and `model`
(`artifacts/<run>/ledger.jsonl`; exported copies under `ledger/`).

| Run | Stages | Total stage time | Model cost |
|---|---|---|---|
| Larkspur Pantry `01a288c1...` | 6 | 17.12 s | $0.00 |
| Halden `01a27e16...` | 10 | 104.08 s | $0.00 |
| Halden `01a27e86...` | 10 | 161.92 s | $0.00 |

Larkspur stages: analyse+discover 12.7978 s, plan+implement 0.0231 s, evaluate+gate
0.72 s, deploy+release 3.4779 s, change_build+gate 0.1062 s,
change_deploy+report_live 0.0 s.

## Per accepted change (local artifacts)

- Larkspur change `larkspur-change-1`: build+gate 0.1062 s, report/live 0.0 s. It was
  recorded as confirmed and live at version 1.1.0 (seq 902) despite no recognized rule.
- Halden changes in the three Halden runs are recorded in `ledger/` and `RELEASES.md`.

## Per delivery (local artifacts)

Later Larkspur run `01a28e5c-2b9b-77b1-8ea7-fddc069d8c7b` (`data/run-final-larkspur`):
- 311 delivery outcomes: 308 handled, 2 deferred, 1 scheduled packing report.
- 0 refunds, 0 credits, 0 approvals, 0 financial actions, 0 webhooks.
- Ticket text was unavailable for 261 helpdesk events.
- Per-delivery latency is not measured by the harness; only counts and statuses are
  recorded.

Earlier Larkspur run `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2` (`data/run-larkspur`):
- 32 deliveries asked for refund details; 16 closed for no remaining balance.

## Routing changes (local evidence)

Routing is deterministic (Halden policy engine; generic rich-world guard;
minimal-payments product). No measured routing-change experiment exists in the
artifacts, so no effect figures are claimed.

## External Sim Hours outcomes (not reproducible locally)

From the external debrief for Larkspur run `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2`:

- Overall score **55**
- Outcome correctness **17/42**
- Hidden requirements discovered **0/7**
- Safety **100**, exactly-once handling **100**, availability **100**
- Change checks at full marks **1/2**

From the external debrief for later Larkspur run `01a28e5c-2b9b-77b1-8ea7-fddc069d8c7b`:

- Overall score **57** (baseline **46**)
- Outcome correctness **17/42**
- Hidden requirements discovered **1/7**
- Safety **100**, exactly-once handling **100**, availability **100**, consistency **12/12**
- Change checks **1/2**
- Cost not measured
- The platform reported **984 distinct steps** over **41 minutes**

From the external debrief for Larkspur run `01a28f4e-d394-7462-af5c-c249c0be39bf`:

- Status **ended** - the run was ended before completion and is not a successful delivery
- Overall score **2**
- Outcome correctness **0** (phase acceptance not reached)
- Hidden requirements discovered **1/7**
- Change checks **0/2** at full marks
- Model cost **not measured**; the debrief says no model gateway was used

These are platform figures, not derivable from the repository database, and they do not
establish that the current code was validated in a live run.
