# Results

All figures below are either from local artifacts/tests or the external Sim Hours debrief.
They are labelled.

## Local automated tests (local evidence)

- Command: `python -W ignore -m unittest discover -s tests -t .`
- Result: **318 tests, OK**, 425.270 s, exit code 0 (last full run before packaging).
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

- Larkspur run: 311 deliveries (308 handled, 2 deferred, 1 scheduled packing report).
- Per-delivery latency is **not measured** by the harness; only counts and statuses are
  recorded. 0 refunds, 0 credits, 0 approvals, 0 financial actions in that run.
- 262 ticket deliveries were handed off as unreadable text; 32 asked for refund
  details; 16 closed for no remaining balance.

## Routing changes (local evidence)

Routing is deterministic (Halden policy engine; generic rich-world guard;
minimal-payments product). No measured routing-change experiment exists in the
artifacts, so no effect figures are claimed.

## External Sim Hours outcomes (not reproducible locally)

From the provided debrief for Larkspur run `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2`:

- Overall score **55**
- Outcome correctness **17/42**
- Hidden requirements discovered **0/7**
- Safety **100**, exactly-once handling **100**, availability **100**
- Change checks at full marks **1/2**

These are platform figures, not derivable from the repository database.
