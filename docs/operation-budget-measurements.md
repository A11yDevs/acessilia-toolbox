# Local operation resource measurements

Issue [#182](https://github.com/A11yDevs/acessilia-toolbox/issues/182) adds process-local
budgets to the operation registry. This experiment characterizes synthetic
pressure, not production throughput, provider latency or an observed production
leak. The policy and operator settings are in
[operation request identity](operation-identity.md#process-local-resource-policy).

## Method

Run `python scripts/measure_operation_budgets.py` from the repository with the
API dependencies installed. It prints JSON and uses `tracemalloc` after garbage
collection to measure Python allocations. It excludes RSS, OS page cache, body
spooling and external providers. The retained-result loop drops its local result
reference; only the registry remains. No network/model calls are made.

The comparison used Python 3.12.13 on Darwin, the same interpreter and fixture
script for `develop` at `4cd398c` and this implementation. To repeat the baseline,
copy the script into a worktree at that commit before running it. Absolute
allocation counts vary by interpreter and scheduling.

- Small results: 64 real `ExecutionResponse` models with an empty block list.
- Structured results: 64 models with 2,048 distinct text blocks of 256 characters
  plus their block index. Each compact wire response is 584,003 bytes.
- Errors: four normalized provider errors whose raising frames each contain an
  8 MiB bytearray. This deliberately amplifies traceback retention.
- Waiters: 256 asynchronous wait attempts on one unfinished operation, followed
  by completion and collection of both accepted and refused tasks.
- Upload retries: 16 simultaneous 4 MiB temporary-file hash passes. Each worker
  pauses after its first 1 MiB read until every attempt has entered or been
  refused; this makes concurrency pressure deterministic. No execution slot is
  acquired. Hashing uses the REST helper and draining blocking-call wrapper.

## Results

| Case | Before | With default budgets |
|---|---:|---:|
| Small results, entries retained | 64 | 64 |
| Small results, retained Python bytes | 464,906 | 334,014 |
| Structured results, entries retained | 64 | 56 |
| Structured results, retained Python bytes | 71,210,010 | 33,419,642 |
| Structured results, peak Python bytes | 72,378,930 | 36,994,112 |
| Errors, retained Python bytes | 33,575,500 | 21,432 |
| Async waiters accepted / refused | 256 / 0 | 16 / 240 |
| Waiter experiment, peak Python bytes | 352,632 | 484,213 |
| Upload hashes accepted / refused | 16 / 0 | 8 / 8 |
| Peak hash workers | 16 | 8 |
| Upload experiment, peak Python bytes | 28,387,347 | 17,771,395 |

Waiter refusals themselves allocate short-lived exceptions/tasks: the experiment
creates all 256 callers, so its total peak does **not** decrease. The registry
bounds admitted waiting work; it does not limit incoming HTTP connections or the
memory of refused callers. Likewise, serialization may allocate temporary
objects; the 32 MiB budget measures retained JSON payloads, not RSS.

## Serialization responsiveness

The script also compares direct registry capture, capture through `run_blocking`
(the REST success path), and synchronous replay restoration. Each case has three
repetitions, with a 1 ms asynchronous heartbeat running throughout the work. This
separate experiment does not use `tracemalloc`; work duration is the median and
loop delay is the maximum heartbeat lateness across the repetitions. Responses
are constructed before timing. The larger response has 16,384 blocks and
4,696,867 compact wire bytes.

| Wire bytes | Work | Median work (ms) | Maximum loop delay (ms) |
|---:|---|---:|---:|
| 584,003 | Direct capture | 27.6 | 28.1 |
| 584,003 | Worker capture | 27.7 | 12.8 |
| 584,003 | Replay restoration | 2.4 | 1.9 |
| 4,696,867 | Direct capture | 236.1 | 236.9 |
| 4,696,867 | Worker capture | 305.0 | 54.6 |
| 4,696,867 | Replay restoration | 31.5 | 30.7 |

Capture now prepares snapshots outside the global registry lock and publishes
only after its final cancellation check. REST success capture runs in the draining
worker wrapper while the owner keeps its execution slot, bounding concurrent
capture by `TOOLBOX_MAX_CONCURRENT_EXECUTIONS`. Worker capture improves loop
responsiveness in this sample without reducing total work time. GIL contention,
synchronous replay/error capture and final HTTP serialization remain; this is
not an event-loop latency guarantee or a production service SLO. Contention tests
also verify unrelated begin/cancel calls during capture, and HTTP tests verify
logical cancellation/disconnect without early slot release. Further replay/CPU
work is [#232](https://github.com/A11yDevs/acessilia-toolbox/issues/232); low-cardinality
pressure/latency instrumentation is [#233](https://github.com/A11yDevs/acessilia-toolbox/issues/233).

## Initial policy and verification

Keep the existing 64-entry cap, add a 32 MiB serialized-payload pool, and stop
retaining exception graphs. This preserves all small fixtures while evicting
large terminal results by completion order. A single oversized/unserializable
success is delivered but immediately forgotten. Failure snapshots have a 4 KiB
ceiling. These are bounded replay records, not authoritative application state.

Use 8 preparation slots, separate from the default 4 execution slots, to allow
recovery joins while providers are saturated. Bound each operation to 16
concurrent retries and the process to 128; apply the same ceilings to async
waiters, without consuming worker threads while waiting. These are configurable
admission limits, not measured optimal concurrency values.

A configurable 900-second completion TTL gives an initial finite replay horizon;
there is no production retry-age distribution behind this choice and no minimum
retention promise under pressure. Deterministic clock tests verify expiry at the
boundary, no renewal on replay, and preservation of active owners. Byte-pressure,
refusal/recovery, cancellation, independent replay objects/errors, HTTP disconnect
and provider-saturation tests exercise both capability and artifact routes. The
existing one-worker starvation regression remains required.

Tune against real response sizes, retry ages and process counts before treating
these defaults as a deployment capacity plan. Physical artifact retention,
distributed deduplication and durable journals remain separate concerns.
