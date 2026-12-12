# D12 re-measurement of `document.table.normalize@2` on the staging deployment (C-10 #1135)

Measurement only: no capability, schema, manifest, provider or contract change, no PR.

This report re-measures the version-2 batch ceiling of `assess_garble` with the
harness now able to select the published version. It is a follow-up to the
Architect's confirmation of 100,000 materialized cells
([#1135 comment 7655605311](https://github.com/A11yDevs/acessilia/issues/1135#issuecomment-7655605311)),
which asked for a re-measurement of `@2` with the updated harness and marked it
non-blocking. Neither the value nor the dimension is decided here: that remains
the maintainer's.

## 1. Deployment, host and revision

| Item | Value |
|---|---|
| Deployment | `https://www.acessilia3.inf.ufg.br/toolbox` |
| Version | `0.2.0`, `image_tag: develop` |
| Git commit at the start | `d5a11c9abc187818f89f125c07355e069a87d1f3` (contains `@2`, from #316 `f9b9201`) |
| Git commit at the end | `fd34491878425dbedc03b377428e0bfbba8485b5` (redeployed mid-round) |
| Capability measured | `document.table.normalize@2` (`table-normalize@2`), provider `docstruct-tables` |
| Extraction used for ingestion | `document.structure.extract@1`, provider `docling` |
| Harness | `scripts/measure_batch_ceiling.py` of this branch, extended with `--version` and `--materialized` |
| Measurement client | this workstation (darwin, x86_64), load average 2.4-10.5 during the runs; the timed work runs on the deployment |
| Wrapper | every measurement through `test-heavy` (`flock` on `~/.cache/agent-tests/heavy.lock`), one invocation at a time, worker limit 2 (the harness has no local worker pool; its only concurrency is `--slots` remote requests) |
| Credential | `TOOLBOX_API_KEY` and `TOOLBOX_BASE_URL` read from the environment only, never printed |

The deployment was rebuilt during the round: runs A-L and the paired rows ran on
`d5a11c9`, run M after the redeploy to `fd34491` (the run files' timestamps place
the redeploy between L and M; `/v1/health` was queried before and after the
runs). The path-scoped diff between the two commits over the measured code
(`operations/table_normalize.py`, `operations/docstruct_envelope.py`,
`providers/docstruct_tables.py`, `capabilities/`, the harness) is empty; the two
source files that changed in between are `api/rest.py` (a dataset-router admission
dependency) and `providers/openai_vlm.py` (slot wait), neither on the
`docstruct-tables` path. Run M repeats the candidate on `fd34491` to confirm the
figures did not move with the redeploy.

## 2. What was measured

`assess_garble` in `@2` rejects a batch whose explicit AST cell records exceed
`MAX_BATCH_MATERIALIZED_CELLS` (100,000) before any table is analysed. The
question is whether the work the ceiling admits still fits the 30 s budget, and
how `@2` compares with `@1` on the same requests.

Each row is the largest request that fits an 8 MiB byte ceiling *and* the given
materialized-cell bound, so the candidate rows are exactly 100,000 materialized
cells:

| Shape | Tables | Request B | Grid cells | Materialized cells |
|---|---:|---:|---:|---:|
| dense-100k-cells (100x1000) | 1 | 1,301,356 | 100,000 | 100,000 |
| rows-100k-cells (10000x10) | 1 | 1,420,156 | 100,000 | 100,000 |
| span-grid (1 span cell) | 500 | 51,499 | 500,000 | 500 |
| text-1mb | 8 | 8,008,405 | 800,000 | 0 |
| single-wide-cells | 1 | 7,901,116 | 79 | 79 |
| corpus (15 real tables cycled) | 500 | 1,279,388 | 11,595 | 11,529 |

Each row is 3 rounds x 4 slots = 12 operation samples, plus one round of 4
concurrent calls through the REST facade (`--service`).

## 3. Results at the candidate value (100,000 materialized cells)

Operation samples are HTTP round trips through the deployment, so they are not
comparable with the published in-process rows of `@1`. `Slowest x ratio` is the
acceptance product against the 30 s budget.

### 3.1 `@2`, runs A, B, C and M (A/B/C on `d5a11c9`; M on `fd34491`)

| Run | Row | Median (s) | Max (s) | max/median | Slowest x ratio (s) | Service round |
|---|---|---:|---:|---:|---:|---|
| A | dense | 4.136 | 4.408 | 1.066 | 9.735 | 200 x4, 4.25-4.33 s |
| A | rows | 5.041 | 5.472 | 1.085 | | 200 x4, 5.35-5.52 s |
| A | span | 1.171 | 1.261 | 1.077 | | 200 x4, 1.17-1.19 s |
| A | text | 3.049 | 3.925 | 1.287 | | 200 x4, 1.94-3.98 s |
| A | wide | 0.984 | 1.751 | 1.779 | | 200 x4, 1.22-2.61 s |
| B | dense | 4.079 | 4.357 | 1.068 | 8.719 | 200 x4, 3.97-4.13 s |
| B | rows | 5.465 | 5.809 | 1.063 | | 200 x4, 5.43-5.52 s |
| B | span | 1.151 | 1.201 | 1.043 | | 200 x4, 1.06-1.07 s |
| B | text | 2.438 | 3.660 | 1.501 | | 200 x4, 2.11-3.44 s |
| B | wide | 1.127 | 1.611 | 1.430 | | 200 x4, 0.78-3.52 s |
| C | dense | 4.124 | 4.254 | 1.032 | 9.918 | 200 x4, 4.57-4.69 s |
| C | rows | 5.642 | 5.971 | 1.058 | | 200 x4, 4.83-5.14 s |
| C | span | 1.316 | 1.646 | 1.251 | | 200 x4, 1.30-1.31 s |
| C | text | 2.832 | 3.630 | 1.282 | | 200 x4, 2.30-4.25 s |
| C | wide | 1.017 | 1.689 | 1.661 | | 200 x4, 0.91-2.92 s |
| M | dense | 3.644 | 3.882 | 1.060 | 10.204 | 200 x4 |
| M | rows | 4.502 | 4.636 | 1.030 | | 200 x4 |
| M | span | 0.976 | 1.123 | 1.150 | | 200 x4 |
| M | text | 1.982 | 3.975 | 2.000 | | 200 x4 |
| M | wide | 0.996 | 2.192 | 2.200 | | 200 x4 |

Medians of the three full runs A/B/C for the two dense forms: dense 4.12 / 4.08 /
4.12 s, rows 5.04 / 5.47 / 5.64 s. The worst acceptance product of the four runs
is **10.204 s against 30 s (34%)** (M); of A/B/C it is 9.918 s (33%).

### 3.2 `@1` on the same requests (comparison)

The same requests, bounded at 100,000 materialized cells, sent to `@1` (which has
no batch ceiling, so the bound is the harness's, not the contract's):

| Run | Row | Median (s) | Max (s) | Slowest x ratio (s) |
|---|---|---:|---:|---:|
| D | dense | 3.508 | 3.890 | 7.371 (all five rows) |
| D | rows | 4.493 | 4.671 | |
| D | span | 0.875 | 0.977 | |
| D | text | 2.342 | 3.695 | |
| D | wide | 0.906 | 1.413 | |
| H | dense | 3.397 | 3.571 | 3.753 |
| paired | rows | 4.764 | 4.907 | 5.054 |

Run D sends the same five rows as A/B/C to `@1`, so it is the like-for-like
comparison at the whole-row level: `@1` worst product 7.371 s against `@2` 8.7-9.9 s
in A/B/C, a difference inside the run-to-run spread (the ratio term, not the
median, drives it).

### 3.3 `@1` versus `@2`, paired rows

| Row | `@1` median / max (s) | `@2` median / max (s) |
|---|---|---|
| dense (H vs G) | 3.397 / 3.571 | 3.461 / 4.384 |
| rows (paired) | 4.764 / 4.907 | 4.593 / 4.680 |

The two versions are within run-to-run noise of each other on the same request:
`@2` adds a ceiling check before analysis and the complete-span grid extent, not
a second pass over the tables. No row shows `@2` materially slower.

### 3.4 What the ceiling refuses

| Run | Request | Materialized cells | Outcome |
|---|---:|---:|---|
| E | 6 dense tables, 7,807,591 B | 600,000 | `400 invalid_input`, `batch_materialized_cells_exceeded` |
| E | 5 rows tables, 7,100,344 B | 500,000 | `400 invalid_input`, `batch_materialized_cells_exceeded` |
| L | 6 dense tables, 7,807,591 B | 600,000 | `400 invalid_input`, `batch_materialized_cells_exceeded` |

The refusal is the documented one and identifies the limit and the observed
count. Its cost is not the analysis: the service calls returned after 8.3-16.8 s,
which is transport plus the multipart spooling of a 7.8 MB body, not table
processing. Compare `@1` on the same 6-table request (run K): median 19.712 s,
max 20.632 s, slowest x ratio 21.602 s against 30 s.

### 3.5 Real corpus

Run J, 500 real tables cycled from `004.pdf`, `006.pdf` and `007.pdf` of
`A11yDevs/acessilia-dataset` at `05da99a`:

| Tables | Request B | Grid | Materialized | Median (s) | Max (s) | Slowest x ratio (s) | Service |
|---:|---:|---:|---:|---:|---:|---:|---|
| 500 | 1,279,388 | 11,595 | 11,529 | 1.942 | 2.047 | 2.158 | 200 x4, 1.94-1.97 s |

This is the same corpus revision as the Architect's reference measurement
(11,225 cells, 2.282 s), reached here through `docling` extraction of the three
documents that produce tables. `001.pdf` yields no table, and `002.pdf` times out
in extraction (`504`, gateway deadline) on this deployment, as recorded before;
it was not retried indefinitely.

### 3.6 Slot scaling

| Run | Slots | dense median (s) |
|---|---:|---:|
| I | 2 | 1.832 |
| A | 4 | 4.136 |

Four concurrent requests cost about 2.3x one pair on the same table, consistent
with a deployment whose slots share one process.

## 4. Is 100,000 supported?

**Yes, on this deployment, with margin: the worst of the runs is 10.204 s against
the 30 s budget (34%), and the dense forms, which do the most work per request,
stay at 3.6-5.6 s median.** `@2` is not slower than `@1` on the same request, and
the ceiling refuses exactly the requests over its value.

These numbers are consistent with the representative round already published
([#1135 comment 7655385431](https://github.com/A11yDevs/acessilia/issues/1135#issuecomment-7655385431):
dense medians 3.38-3.50 s, worst product 4.145 s). This round's dense medians are
3.64-4.14 s; its worst product is larger (8.7-10.2 s) because the acceptance
product takes the largest max/median ratio of any row, and here that ratio comes
from the `single-wide-cells` row (1.78-2.20) and from the text row, not from the
dense forms, whose ratio stays at 1.03-1.10.

## 5. Gaps and limitations (open)

- **Host and concurrency.** A single staging deployment, with 4 client-side slots;
  its own slot configuration, replica count and production concurrency were not
  validated. Absolute times are for this deployment.
- **Corpus.** The real tables reach only 11,529 materialized cells with 500 tables:
  the corpus cannot reach the candidate scale, so the 100,000-cell rows are
  synthetic shapes. Real tables over 100,000 cells were not measured.
- **Timing protocol.** Operation samples are remote round trips (queueing,
  transport and network included), not the in-process provider work of the
  published `@1` rows; the two are not comparable. The bracket at 50,000 cells
  (run F) produced no row, because a single dense table already exceeds 50,000
  cells; 200,000 and 300,000 were not re-measured this round, and the Architect's
  round covers 200,000/300,000/600,000.
- **Redeploy mid-round.** Runs A-L and the paired rows measured `d5a11c9` and M
  measured `fd34491`; the measured code is identical between them, and M
  confirms the candidate value on the newer build, but a single-build round was
  not possible.
- **Only `assess_garble`.** The other three operations are not covered by the
  batch ceiling, by design, and were not measured here.

## 6. Reproduction

From the Toolbox repository root, one invocation at a time:

```sh
export TOOLBOX_BASE_URL=https://www.acessilia3.inf.ufg.br/toolbox
export TOOLBOX_API_KEY=...            # never on the command line

# @2 at the candidate value, 3 rounds x 4 slots, with the REST facade column
test-heavy .venv/bin/python scripts/measure_batch_ceiling.py --remote --version 2 \
    --materialized 100000 --rounds 3 --slots 4 --service --json run-v2-100k.json

# the same requests against @1, for comparison
test-heavy .venv/bin/python scripts/measure_batch_ceiling.py --remote --version 1 \
    --materialized 100000 --rounds 3 --slots 4 --service --json run-v1-100k.json

# the real corpus row
test-heavy .venv/bin/python scripts/measure_batch_ceiling.py --remote --version 2 \
    --materialized 100000 --corpus <pdfs> --corpus-tables 500 --corpus-provider docling \
    --shapes corpus --rounds 3 --slots 4 --service --json run-v2-corpus.json
```

Raw samples: `/tmp/d12-v2/run-*.json` on the measuring workstation.
