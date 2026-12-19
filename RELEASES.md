# Releases

Every recorded release used the **harness repository** as `repo_url` and a commit of the
harness itself as `commit_sha`. No separate product repository exists for any product, so
the commits below are not product-repository commits and cannot satisfy the rubric gate
that requires a product-repository commit. Times are the local `created_at` timestamps.

Harness repository: `https://github.com/tigrem/delivery-harness`

## Halden Trail (`halden-order-1`)

| Version | Commit | Time (UTC) | Sim Hours run | Seq |
|---|---|---|---|---|
| 1.0.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T03:02:32Z | `01a27ccd-1236-733e-920e-626de6d44b02` | 46 |
| 1.1.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T03:06:28Z | `01a27ccd-1236-733e-920e-626de6d44b02` | 249 |
| 1.0.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T09:04:05Z | `01a27e16-c0b6-75b3-b528-e9a9314c09f0` | 43 |
| 1.1.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T09:08:13Z | `01a27e16-c0b6-75b3-b528-e9a9314c09f0` | 320 |
| 1.0.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T11:07:24Z | `01a27e86-bcf9-7597-b4d5-af7e818248ec` | 43 |
| 1.1.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T11:11:46Z | `01a27e86-bcf9-7597-b4d5-af7e818248ec` | 236 |

The interim Halden run is the recorded interim submission. The repeated versions are
separate runs against the same harness commit.

## Larkspur Pantry (`larkspur-order-1`)

| Version | Commit | Time (UTC) | Sim Hours run | Seq |
|---|---|---|---|---|
| 1.0.0 | `bdcc3c136865a72e4ec6e7140b37f2a4f723266a` | 2026-12-18T10:45:59Z | `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2` | 17 |
| 1.1.0 | `bdcc3c136865a72e4ec6e7140b37f2a4f723266a` | 2026-12-18T11:03:25Z | `01a288c1-faa2-76d8-bcf8-2c9d04a3c2e2` | 902 |

Version 1.1.0 was reported live even though the change request
(`artifacts/run-larkspur/molds/larkspur-order-1/change-larkspur-change-1.json`) was
`{"recognized": false}` and the active policy was unchanged from 1.0.0 apart from the
version. The current code holds such generic changes in `needs_review`.

## Contract-check validation product (`check-order-1`)

| Version | Commit | Time (UTC) | Run | Seq |
|---|---|---|---|---|
| 1.0.0 | `3bb268874d5a7e4ee58991794b353ba50a218b9b` | 2026-12-16T00:44:45Z | `01a27c4f-128c-75a3-b9a0-cbe5562966f3` | none |

This is the local contract-check world, not a client product.
