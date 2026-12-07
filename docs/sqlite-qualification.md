# SQLite WAL Deployment Qualification (Toolbox #255/#257)

Closes the "pending deployment qualification" item from
`docs/durable-operations-store.md` §6: *"Pinned production container build shipping
upstream SQLite >= 3.51.3 with verifiable provenance (`python:3.12-slim` currently
ships 3.46.1, which the startup guard rejects)."*

This document is deliberately generic in its procedure (§§1-3) so it can be reused
verbatim for any other Python/SQLite service — in particular **Core's own journal**
(§6) — without re-deriving the approach.

## 1. The problem

`python:3.12-slim` (Debian trixie) bundles `libsqlite3` **3.46.1**. SQLite's own
WAL-reset corruption fix landed in upstream **3.51.3** (2026-03-13). Pinning a newer
`sqlite3` **Python package** does nothing here: the stdlib `sqlite3` module is a thin
C extension that `dlopen`s the **system** `libsqlite3.so.0` at runtime — the Python
package version is irrelevant to which engine actually executes. The only two ways to
get a newer engine are rebuilding Python against a newer system library, or replacing
the system library Python already dynamically loads. We do the latter: it requires no
Python rebuild and works identically on every Debian-based Python image.

## 2. Procedure: official, checksum-verified build (`Dockerfile`)

`Dockerfile`'s `sqlite-build` stage:

1. Downloads the **official amalgamation release** directly from `sqlite.org`
   (`https://www.sqlite.org/<year>/sqlite-amalgamation-<version>.zip`) — the
   "distribuidor oficial" referenced in this qualification's scope.
2. Verifies its **SHA3-256** against the value `sqlite.org` itself publishes on
   <https://www.sqlite.org/download.html> (not a hash we computed and are trusting
   blindly — the one the distributor published). The build fails closed
   (`exit 1`) on any mismatch.
3. Compiles it with `gcc -shared -Wl,-soname,libsqlite3.so.0 ...` — **the same SONAME**
   Debian's own `libsqlite3-0` package uses.
4. The `base` stage overwrites `/usr/lib/<triplet>/libsqlite3.so.0.8.6` (the real file;
   the existing `libsqlite3.so.0` symlink already points at that exact name) with this
   build, for whichever multiarch triplet (`x86_64-linux-gnu` / `aarch64-linux-gnu`)
   matches the image's own `uname -m` — resolved at build time, not hardcoded, so the
   same `Dockerfile` is correct on both `amd64` and `arm64` buildx targets.
5. Explicitly rejects the build unless both the Python module and SQL engine report
   SQLite `>= 3.51.3` inside that same
   `RUN` layer, so a broken override fails the image build itself, not just the
   runtime guard later.

Current pin: **SQLite 3.54.1** (`sqlite-amalgamation-3540100.zip`,
SHA3-256 `92281c86e2957f9b9305890f9ac04204caa7b677cc868dc326d942689df28e30`), the current
official stable release at qualification time — satisfies the `>= 3.51.3` floor with
the most recent upstream fixes. Bumping the pin later: fetch the new release's
official SHA3-256 from `sqlite.org/download.html` and update the two `ARG`s together
(`SQLITE_VERSION`, `SQLITE_SHA3_256`); the build refuses to proceed if the checksum
doesn't match what you pinned.

**Why this and not a `pysqlite3-binary` wheel:** that package vendors its own SQLite
build under a *different* Python module (`pysqlite3`, not `sqlite3`), so every call
site (`acessilia_toolbox.core.durable_operations*`, which imports stdlib `sqlite3`
directly, by design: "zero Core/SDK imports... pure Python standard-library
`sqlite3`") would need to change, and the guard's own premise — verifying the
*effective* library the **stdlib** module loaded — would no longer hold. Overwriting
the system library keeps `import sqlite3` meaning the same thing everywhere while
actually changing what it loads.

## 3. Verification layers (defense in depth, not either/or)

| Layer | What | Where |
| --- | --- | --- |
| Build-time | Explicit module + SQL-engine version rejection after the override | `Dockerfile`, `base` stage |
| Process startup (fail-closed) | `require_supported_sqlite_version()` — explicit `raise`, never `assert`, so `python -O` cannot disable it | `durable_operations_policy.py`, called from `DurableOperationStore.__init__` via the app factory |
| Runtime, per call | `inspect_effective_sqlite_version()` queries **three** independent signals on the same ephemeral `:memory:` connection: `sqlite3.sqlite_version_info` (C module init), `SELECT sqlite_version()` (live engine), and `SELECT sqlite_source_id()` (upstream commit/timestamp provenance) | same module |
| Operational diagnostics | `sqlite_source_id` surfaced on `SqliteRuntimeInfo`, `DurableStoreReadiness`, `DurableStoreObservabilitySnapshot`, and `DurableOperationStore.inspect_pragmas()["sqlite_source_id"]` | `durable_operations.py`, `durable_operations_observability.py` |

**Why `source_id` matters:** `engine_version` is just a string a vendor backport can
reproduce (Debian itself does this — see §4's negative evidence, where the *rejected*
3.46.1 build's `source_id` shows a `...aalt1` Debian-patch suffix, not an upstream
`sqlite.org` commit hash). `sqlite_source_id()` returns the exact upstream commit hash
and build timestamp baked into `sqlite3.c` at the SQLite project's own release time —
something only a genuine unmodified upstream release reproduces, and the signal an
operator can independently cross-check against `sqlite.org`'s published release notes
for the pinned version. `inspect_effective_sqlite_version()` takes the **conservative
minimum** of the module-reported and engine-queried version tuples specifically so a
partial spoof of either signal alone cannot pass.

## 4. Reproducible evidence (commands + real output)

All commands below were run against this branch's actual `Dockerfile` on this host
(`darwin/amd64`, Docker `28.3.2`). No step uses `monkeypatch` or any other
test-double; every value is queried from a real running container.

```console
$ docker build --target production -t acessilia-toolbox:sqlite-qual .
# ...
$ docker image inspect acessilia-toolbox:sqlite-qual --format '{{.Id}}'
sha256:7eb10c69d74bdc11c493a0d00786f28b8b62c2b20792b7bf8fba3a9dcb695b73

$ docker run --rm acessilia-toolbox:sqlite-qual python3 -c "
import sqlite3
print('module', sqlite3.sqlite_version, sqlite3.sqlite_version_info)
c = sqlite3.connect(':memory:')
print('engine', c.execute('select sqlite_version()').fetchone()[0])
print('source_id', c.execute('select sqlite_source_id()').fetchone()[0])
"
module 3.54.1 (3, 54, 1)
engine 3.54.1
source_id 2026-10-16 14:45:20 555e07ef33f69a0957d24d8e555b702464a131d6f1607f4c3c1e4551e8e6ca76
```

### Negative control: the same `Dockerfile`, override disabled (`SQLITE_PATCH_ENABLED=0`)

```console
$ docker build --target production --build-arg SQLITE_PATCH_ENABLED=0 \
    -t acessilia-toolbox:sqlite-unqualified .
$ docker run --rm acessilia-toolbox:sqlite-unqualified python3 -c "
from acessilia_toolbox.core.durable_operations_policy import require_supported_sqlite_version
require_supported_sqlite_version()
"
Traceback (most recent call last):
  ...
acessilia_toolbox.core.durable_operations_policy.SqliteVersionUnsupportedError:
durable SQLite WAL operational store requires upstream SQLite >= 3.51.3
(WAL-reset corruption fix), but effective loaded library is 3.46.1
(module=3.46.1, source_id='2024-08-13 09:16:08
c9c2ab54ba1f5f46360f1b4f35d849cd3f080e6fc2b6c60e91b16c63f69aalt1');
vendor backports are not implicitly accepted
```

### Negative control, process level: the real app refuses to start

```console
$ docker run --rm -e TOOLBOX_DURABLE_OPERATIONS_DB=/tmp/durable/ops.db \
    -e TOOLBOX_ALLOW_UNAUTHENTICATED=1 acessilia-toolbox:sqlite-unqualified
# uvicorn's own config.load() raises SqliteVersionUnsupportedError before
# accepting a single connection; container exits 1. See the app's own
# startup traceback in the test's captured stderr for the exact frame
# (DurableOperationStore.__init__ -> require_supported_sqlite_version).
```

### Positive control: the real running app, single-host WAL profile

```console
$ docker run -d --name toolbox-qual -e TOOLBOX_DURABLE_OPERATIONS_DB=/tmp/durable/ops.db \
    -e TOOLBOX_DURABLE_AUTHORITY_ID=qual-positive -e TOOLBOX_ALLOW_UNAUTHENTICATED=1 \
    -p 18002:8002 acessilia-toolbox:sqlite-qual
$ docker exec toolbox-qual python3 -c "
from acessilia_toolbox.core.durable_operations import DurableStoreConfig, DurableOperationStore
cfg = DurableStoreConfig.from_env()
store = DurableOperationStore(cfg); store.initialize()
import json; print(json.dumps(store.inspect_pragmas(), indent=2))
"
{
  "journal_mode": "wal",
  "synchronous": 2,
  "busy_timeout": 5000,
  "foreign_keys": 1,
  "wal_autocheckpoint": 1000,
  "journal_size_limit": 67108864,
  "mmap_size": 0,
  "temp_store": 2,
  "page_size": 4096,
  "auto_vacuum": 0,
  "sqlite_version": "3.54.1",
  "sqlite_source_id": "2026-10-16 14:45:20 555e07ef...e6ca76",
  "authority_id": "qual-positive"
}
```

`synchronous=2` is SQLite's internal encoding for `FULL`; `journal_size_limit`
67108864 = 64 MiB; `mmap_size=0`; `busy_timeout=5000`; `foreign_keys=1` (`ON`) — this
is exactly the Toolbox #255/#257 single-host WAL profile
(`WAL, synchronous=FULL, busy_timeout=5000, foreign_keys=ON,
journal_size_limit=64MiB, mmap_size=0, BEGIN IMMEDIATE`), queried from pragmas on a
live connection inside the real container, not asserted from configuration.

### Automated, repeatable form of all four controls above

`tests/integration/test_sqlite_wal_qualification.py` encodes exactly the four
scenarios above (qualified image version/provenance, unqualified image real
rejection, unqualified app process real crash-on-start, qualified app's live PRAGMA
profile + readiness). It is **heavy** (builds Docker images) and **opt-in**, per this
repo's local-resource policy — never runs as part of the default suite or CI unless
explicitly invoked:

```console
$ test-heavy env TOOLBOX_RUN_SQLITE_IMAGE_QUALIFICATION=1 \
    .venv/bin/python -m pytest tests/integration/test_sqlite_wal_qualification.py -v
# 5 passed
```

## 5. Limitations (explicitly out of scope here)

- **Host-reboot / power-loss qualification** on the target local POSIX storage is a
  separate exercise from this container-build qualification and from the
  process-crash (`SIGKILL`/`os._exit(137)`) regression tests already in
  `tests/unit/test_durable_operations_w1_regressions.py`. Not addressed by this work.
- **Checksum pin is manual.** `SQLITE_VERSION`/`SQLITE_SHA3_256` do not auto-update;
  bumping the pin is a deliberate, reviewed change (§2), by design — this is a
  qualification floor, not a rolling dependency.
- **Multiarch coverage is amd64/arm64 only** (the two triplets `python:3.12-slim` is
  published for). An unlisted architecture fails the build explicitly rather than
  silently skipping the override.
- **This does not activate anything.** The durable store stays opt-in
  (`TOOLBOX_DURABLE_OPERATIONS_DB` unset by default); ADR-0040 stays `observe`; no
  gate changes. This qualification only makes the *floor itself* achievable in a real
  pinned image when an operator does opt in.
- **No PostgreSQL, broker, or other infrastructure was introduced.** The qualification
  stays SQLite-first and single-host, consistent with Toolbox #255/#257's own scope.
- Integrated Core `#639`/`#640` HTTP qualification and any ADR-0040 `enforce`
  activation remain separate, unaddressed items (per
  `docs/durable-operations-store.md` §6).

## 6. Reusable procedure for Core's journal

Core owns its own journal independently (no database is shared across components —
see `docs/durable-operations-store.md` §1). To qualify Core's own SQLite-backed
journal the same way:

1. Copy the `sqlite-build` stage from this repo's `Dockerfile` verbatim into Core's
   own Dockerfile (or a shared base image both repos build from, if one exists).
   Re-verify the SHA3-256 for whichever version Core wants to pin, independently —
   do not assume the same pinned version without checking Core's own floor
   requirement.
2. In Core's own `base`/runtime stage, add the same `COPY --from=sqlite-build ...` +
   arch-detection `install` + `ldconfig` + explicit build-time version check. No other change is
   required to Core's image: this works for **any** process that imports the stdlib
   `sqlite3` module, including ones that have never heard of the Toolbox.
3. Core needs its own equivalent of
   `inspect_effective_sqlite_version()`/`require_supported_sqlite_version()` —
   this file's logic is small (~40 lines in `durable_operations_policy.py`) and
   has no Toolbox-specific dependency; it can be copied and adapted to Core's own
   error/HTTP-status conventions directly. Capture `sqlite_source_id` from the start
   rather than retrofitting it later, following the "conservative minimum of multiple
   signals" pattern (version_info ∧ engine query ∧ source_id) described in §3.
4. Wire the resulting guard into Core's own journal startup/readiness path at the
   same point this store does: strictly before opening or creating any database file,
   never via `assert`.
5. Reuse this qualification's negative-control technique directly: a build-arg toggle
   on the SAME Dockerfile stage (this repo's `SQLITE_PATCH_ENABLED`) lets Core prove
   its own guard fails closed against the real unpatched library, without hand
   maintaining a second, divergent Dockerfile just for that test.
