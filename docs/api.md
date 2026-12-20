# API and Protocols

## Overview

Acessilia Toolbox is designed to expose the same normalized capabilities
through REST and MCP.

The exact wire schema is intentionally versioned and should evolve
independently from provider APIs.

## REST

Suggested resource groups:

``` text
GET  /v1/health
GET  /v1/ready
GET  /v1/capabilities
GET  /v1/capabilities/{capability_id}
POST /v1/capabilities/{capability_id}:execute

GET  /v1/providers
GET  /v1/providers/{provider_id}
GET  /v1/providers/{provider_id}/health

POST /v1/operations/{operation_id}:cancel  # best-effort, returns the state
POST /v1/artifacts                       # returns artifact/reference@1
GET  /v1/artifacts/{artifact_id}
GET  /v1/artifacts/{artifact_id}/metadata  # the stored record

GET  /v1/planning/domain
GET  /v1/planning/capabilities/{capability_id}
```

### Readiness: `GET /v1/ready`

The public readiness route checks the capability catalogue, the structural
provider selected by `TOOLBOX_READY_PROVIDER`, and artifact storage. A `provider`
query may repeat that configured provider; requesting a different provider
returns HTTP 400 so anonymous callers cannot trigger arbitrary provider health
checks. For an accepted provider, the response is HTTP 200 when all three
boolean checks pass, or HTTP 503 otherwise. Both responses use the same schema.

Storage readiness follows the write policy of the store actually in use:

- A writable primary makes storage ready in every fallback mode.
- After primary failure, a writable fallback makes storage ready only in
  `local` or `shared` mode **and** only when the primary failed with an eligible
  availability error (timeout, communication or recognized service outage).
  Permission/credential/configuration, service-rejection and internal failures
  cannot be masked by a healthy secondary; storage remains unavailable.
- If both backends are unavailable for writes, storage is unavailable.
- Without a usable S3 configuration, the filesystem can be the sole primary;
  `TOOLBOX_ARTIFACT_FALLBACK_MODE=disabled` does not disable its writes.

The `checks.catalog`, `checks.structure` and `checks.storage` fields remain
booleans. The separate, optional `storage` object describes the same cached
write evaluation:

``` json
{
  "status": "unavailable",
  "checks": {"catalog": true, "structure": true, "storage": false},
  "storage": {
    "write_backend": null,
    "fallback_mode": "disabled",
    "unavailability_code": "write_unavailable"
  }
}
```

`write_backend` names the backend able to serve writes (`s3` or `filesystem`),
or is `null` when unavailable. `fallback_mode` is the effective failover policy,
or `null` for a single store. `unavailability_code` is `null` when writable;
otherwise it is `not_configured` (no store), `write_unavailable` (no permitted
backend accepts writes), or `probe_unsupported` (unsupported store probe).
Exception details remain in server logs. If the optional diagnosis cannot be
validated, `storage` is `null`; the observed boolean checks keep their values.
When a permitted fallback serves writes, its backend is reported and the server
logs the degraded primary.

Storage results, including failures and their diagnosis, are cached together
for five seconds to limit public probes and S3 writes. A cache hit does not run
a second probe to explain its status. S3 checks write permission using a fixed,
immutable object; bucket access alone does not prove upload permission.

This write probe does not verify artifact readability. Existing backup artifacts
remain readable after a missing object or an eligible availability failure, in
every mode including `disabled`; permanent configuration, service-rejection and
internal failures stop the read instead of searching the backup. Readiness is a
cached observation, not a guarantee about every future request or every provider.
A `/v1/ready` 503 is a readiness verdict; it does not replace the artifact
operation's own 500/502/503 error classification. The current Compose
healthchecks use `/v1/health`; they do not switch routing based on this change.

### Capability catalogue: `providers` and `declared_providers`

`GET /v1/capabilities` and `GET /v1/capabilities/{capability_id}` return two
provider lists per capability:

| Field | Content |
|---|---|
| `providers` | Providers **registered in this deployment** that implement the capability: what a client can execute here. |
| `declared_providers` | Providers the **manifest binds**, including opt-in ones this deployment does not register (e.g. `teleocr`). |

``` json
{
  "id": "document.structure.extract",
  "providers": ["docling", "mineru", "nougat"],
  "declared_providers": ["docling", "mineru", "nougat", "teleocr"]
}
```

The two lists are independent: `providers` is **not** a subset of
`declared_providers`. The executor accepts any registered provider that
implements the capability, bound in the manifest or not, so such a provider is
listed in `providers` only.

> **Contract change.** `providers` used to list the manifest bindings (what
> `declared_providers` lists now). The field keeps its name and type, but its
> content changed: a client that enumerated the bindings now sees the
> executable providers, which can be fewer (an opt-in provider not registered)
> or more (a registered provider the manifest does not bind). Read
> `declared_providers` for the bindings. MCP follows the same rule (see
> [MCP](#mcp)).

### Capability versions

A capability can be published in more than one version (for example
`pdf.render@1` and `pdf.render@2`; see [pdf-render.md](pdf-render.md)).

- **Catalogue:** `GET /v1/capabilities` lists every version, in ascending
  order. The `latest` field is `true` on the highest version of each
  capability, the one a request without a version executes. Do not take the
  first entry for an `id` as the default.
- **Detail:** `GET /v1/capabilities/{capability_id}?version=N` returns version
  `N`; without `version`, the latest.
- **Execution:** `POST /v1/capabilities/{capability_id}:execute` takes an
  optional `version` form field. **Without it, the latest version runs**, so
  publishing a new version changes what unversioned clients receive: pin
  `version` when a client depends on a contract.
- **Cache:** `no_cache=true` skips the execution-cache read; a cacheable
  capability still writes its result, so the next normal request can hit it.
  A non-cacheable capability neither reads nor writes the execution cache.
- **Planning:** `GET /v1/planning/domain` and
  `GET /v1/planning/capabilities/{capability_id}` (which also accepts
  `?version=`) describe the latest version unless asked otherwise, in the
  propositional dialect of [PDDL Integration](pddl.md#dialect). They answer
  `422` `planning_not_representable` instead of a partial domain when a
  manifest omits `semantics` or declares no effect.
- **MCP** exposes one tool per capability, which runs the latest version; MCP
  tools take no version (see [MCP](#mcp)).
- **CLI:** `acessilia-toolbox execute` takes `--capability-version N`. Binary
  outputs of by-reference capabilities are written next to the JSON document.

### Listing capabilities with provider versions

The catalogue publishes capability versions and registered provider ids;
provider versions live in the provider registry. To see both together, run:

```bash
TOOLBOX_BASE_URL=https://toolbox.example \
TOOLBOX_API_KEY=... \
  ./scripts/list-capabilities.sh
```

The script joins `GET /v1/capabilities` and `GET /v1/providers` and prints one
row per capability/provider pair with the capability version, provider version,
transport and endpoint. It lists the latest version of each capability by
default and prompts for a missing base URL or API key when stdin is a terminal.
It requires `curl` and `jq`.

Long-running operations may require an external job/queue abstraction.
If asynchronous job state is exposed through the Toolbox, its
authoritative state must live in an external state service rather than
process memory.

## Layout response contract

`document.layout.analyze@1` returns the document described by
`artifact/layout-analysis@1`: compact pages/regions or the existing canonical
processing manifest with layout metadata. Both use page arrays. See
[Layout-analysis result contract](layout-contract.md) for the variant fields,
coordinate conventions, examples and compatibility rules.

## Dataset response contracts

The published contract's `dataset_routes` and each OpenAPI operation's
`x-toolbox-dataset-binding` identify the exact capability version and normative
response schema for dedicated dataset routes. Listings contain summaries;
sampling contains full items; sync returns an array of events. See
[Dataset REST response contracts](dataset-contracts.md) for every route,
schema, pagination rule and the refresh workflow.

Dataset callers must pass raw, unencoded literal artifact paths and revisions
(do not pre-encode characters such as `#`, `?`, `%`, spaces or non-ASCII text);
each dataset provider percent-encodes them once for its upstream URL. Omitting
`revision` (`None`) selects the dataset's default revision, while an explicit
empty `revision` (`""`) is rejected with `400 invalid_input`. Both the GitHub
and Hugging Face providers share one relative-path validator
(`providers/dataset_paths.py`) that rejects empty values, raw backslashes, empty
or dot segments, and recursively percent-decoded root escapes, NUL bytes or
`.`/`..` traversal segments before issuing any upstream request, while
preserving non-traversal literal names containing `%` sequences.

## Dataset provider revisions and references

The GitHub provider defaults to a pinned Acessilia Dataset commit. Set
`config.default_revision` on the `dataset-github` descriptor to use another
full SHA. Use `revision` to pass a SHA, branch or tag. For requests that read
Dataset contents, the provider resolves the revision once and uses that
commit for all reads. The catalog and description use local configuration.
Use the splits endpoint to check which splits exist at a revision. See the
[provider default](../src/acessilia_toolbox/providers/dataset_github.py).

| Layout | Advertised splits and references |
|---|---|
| Legacy, without `input_path` or a references manifest | `input`, plus `intermediate` and `outputs` when their manifests exist. Numbered files keep their stored ID filenames and named files keep their basenames. The formula CSV is required at `9ed07b2` and applies to items with a matching row. |
| Transition, with the v1.2.0 references manifest and legacy manifests | Input annotations come from the v1.2.0 manifest. Available legacy splits carry `deprecated: true`. |
| v1.2.0 layout, with `input_path` and the references manifest | `input` items carry versioned task coverage and reference selectors. |

A revision that declares the new layout requires a valid
`references/manifest.csv` and its schema. The provider validates selectors,
counts and reference contents against schemas at the effective SHA. Split
summaries verify references before reporting ground truth, and item queries
check that the input and available legacy artifacts exist. See the
[Dataset response contracts](dataset-contracts.md#summaries-and-full-items)
for revision fields, reference metadata and empty-result behavior.

The transition plan keeps `intermediate` and `outputs` available with the
deprecation flag for at least one release before removing them from the
default layout. Use a full commit SHA to access a historical revision where
the split manifest is available.

## Authentication

The REST API requires Bearer token authentication with the key in the
`TOOLBOX_API_KEY` environment variable.

- **`TOOLBOX_API_KEY` set**: every endpoint **except `GET /v1/health`**
  requires an `Authorization: Bearer <token>` header matching the configured
  key. Tokens are compared in constant time.
- **`TOOLBOX_API_KEY` empty or unset**: the application **refuses to start**
  (`ConfigurationError`). A forgotten key used to leave every endpoint open.
- **Local development only**: set `TOOLBOX_ALLOW_UNAUTHENTICATED=1` to start
  without a key; every endpoint is then open and a warning is logged. Never set
  it on a shared or exposed host.

### Usage

``` bash
# Generate a key
openssl rand -hex 32

# Set it in .env
TOOLBOX_API_KEY=7a9b8c3d2e1f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8

# Authenticated request
curl -H "Authorization: Bearer 7a9b8c3d2e1f..." \
  http://localhost:8002/v1/capabilities

# Health check remains public
curl http://localhost:8002/v1/health
```

### Error responses

| Status | Code | Meaning |
|--------|------|---------|
| 401 | `authorization_failed` | Missing, malformed, or invalid token |

The OpenAPI document at `/v1/openapi.json` includes the security scheme
and can be explored interactively at `/v1/docs` (Swagger UI).

## VLM chat gateway

`POST /v1/vlm/chat/completions` relays an OpenAI chat-completions request to an
OpenAI-compatible VLM provider (`qwen3-vl-8b`). The agentic core points its
own OpenAI-compatible client here instead of at the model server, so that:

- its requests share the provider's `max_concurrency` limiter with the VLM
  capabilities, and the server never receives more requests than it has
  parallel slots;
- the model server's key stays with the Toolbox; the caller authenticates with
  `TOOLBOX_API_KEY`.

The same route answers at `POST /v1/vlm/v1/chat/completions`, in every
Toolbox (gateway mode or not), so `/v1/vlm` also works as a model server's
root. A Toolbox whose VLM provider points at another Toolbox's `/v1/vlm`
posts `{endpoint}/v1/chat/completions` and checks `{endpoint}/health`, as it
would against llama-server.

The body's `model` is the provider id; the Toolbox replaces it with the
provider's `config.model` and sends the provider's `api_key`. The response
streams as server-sent events only when the body sets `"stream": true`; any
other `stream` value is sent to the server as `false`.

The request waits for a free slot for at most the provider's
`slot_wait_seconds` (its `timeout_seconds` when unset), then gets
`timeout_seconds` at the server. A slot can stay taken for a whole long
generation, so the wait has its own, longer bound: the shipped `qwen3-vl-8b`
waits up to 1800 s, then gets 600 s.

**A client's own timeout must be longer than `slot_wait_seconds` +
`timeout_seconds`, with a margin.** At exactly the sum the client gives up
first and never reads the 504, and the wait can overrun its bound by up to
0.5 s (the polling interval). For `qwen3-vl-8b` that is more than 2400 s; the
core's `MODEL_CALL_TIMEOUT_SECONDS=2700` leaves 300 s.

The gateway takes a slot without queueing behind a capability already blocked
on the same limiter, so under heavy gateway load a capability may wait longer
for its turn. A client that disconnects, while waiting or
during the generation, frees its slot, and the upstream connection is closed
so the server stops generating.

Errors the gateway raises itself, an unexpected failure (500) included, have
the OpenAI shape, `{"error": {"message", "type", "code"}}`, with the Toolbox
error code (see [Errors](#errors)) in `type` and `code`; a 401 also carries
`WWW-Authenticate: Bearer`. Unlike the rest of the API, the gateway does not
use the Toolbox envelope: OpenAI-compatible clients such as Agno read the
message only from `error.message`, and reported the envelope as "Unknown model
error". The model server's errors are relayed as they are; llama-server and
vLLM answer in the OpenAI shape, but the gateway does not rewrite them.

| Status | Source | Meaning |
|--------|--------|---------|
| 400 | Toolbox | Body is not a JSON object with a string `model`, or the provider is not an OpenAI-compatible VLM |
| 401 | Toolbox | Missing or invalid `TOOLBOX_API_KEY` |
| 404 | Toolbox | `model` names no provider |
| 499 | Toolbox | The client disconnected; it never sees this status, which only appears in access logs |
| 502 | Toolbox | The model server rejected the Toolbox's own key |
| 500 | Toolbox | Unexpected failure in the gateway (logged with its traceback) |
| 503 | Toolbox | The model server is unreachable |
| 504 | Toolbox | No free slot within `slot_wait_seconds`, or no answer from the model server within `timeout_seconds` |
| any other | Model server | Relayed as is, for example a 400 for a request larger than the context window |

The core uses it with its `toolbox` client:

``` bash
AI_CLIENT=toolbox
TOOLBOX_BASE_URL=http://toolbox:8002
TOOLBOX_API_KEY=<TOOLBOX_API_KEY>
TOOLBOX_VLM_PROVIDER=qwen3-vl-8b
```

`GET /v1/vlm/health` (same key) probes every OpenAI-compatible VLM provider of
this Toolbox, concurrently: 200 with `"status": "healthy"` when all of them
answer, 503 with `"unhealthy"` otherwise, and each provider's `ProviderHealth`
in `providers`. A VLM provider whose adapter cannot be built (no
`config.model`, for instance) is unhealthy with the reason in `detail`, and a
Toolbox with no VLM provider at all answers 503.
A Toolbox whose `qwen3-vl-8b` points at another Toolbox's gateway
(`{endpoint}/v1/vlm`) reaches this route from its provider health check.

### Gateway mode

`acessilia_toolbox.api.gateway_app:create_gateway_app` starts the same package
with only `GET /v1/health` and the `/v1/vlm` routes, without `/v1/docs` or
`/v1/openapi.json`, in one process (its limiter is per process: no `--workers`).
Run next to a model server
shared by several environments, it is the server's one client, and every
environment's Toolbox points its VLM provider at it; see
[docs/tools.md](tools.md#vlm-gateway) and `deploy/vlm-gateway/`.

## Execution request

``` json
{
  "input": {
    "artifact_id": "sha256:..."
  },
  "provider": "docling",
  "parameters": {}
}
```

<a id="rest-parameter-json-policy"></a>

### Shared parameter JSON policy

The REST `parameters` field (for named and unnamed requests), CLI
`execute --parameters` and constructed dataset parameters, MCP execution
parameters and merged flat/nested dataset parameters share one JSON-object
policy. REST and CLI omission or an empty field means `{}`. MCP preserves its
existing omitted/empty `None` convention and accepts objects or legacy JSON
strings. All paths use these rules:

- Object keys must be unique within each object, including nested objects and
  keys that become equal after JSON escape decoding.
- Numbers must be finite: `NaN`, `Infinity`, `-Infinity` and float overflow such
  as `1e999` are refused.
- Decoded keys and strings must be representable in UTF-8. Valid escaped
  surrogate pairs and escaped controls (such as `\u0000`) are accepted; unpaired
  surrogates, a leading BOM and literal invalid JSON/control characters are
  refused. Unicode is preserved without normalization.
- Encoded parameter text is limited to 1 MiB (1,048,576 UTF-8 bytes) before
  decoding. Nesting is limited to 64 decoded object/array containers on any
  path, counting the root object. Decoded traversal is limited to 100,000
  values, including repeated visits to a shared subtree. Decoder recursion
  failures also produce a controlled refusal.
- The byte limit is checked before parsing; depth and value limits apply after
  decoding. The decoder materializes the document, so transport framing, request
  buffers and process memory remain separate limits. Depth is not presented as a
  general DoS or memory guarantee, and the value budget bounds traversal work,
  not allocation inside the decoder.

Text decoding rejects duplicate keys while the original pairs are available.
Already-decoded MCP objects are checked for finite values, UTF-8-encodable
strings, string keys, JSON value types and depth. A dictionary validator cannot
recover duplicate keys discarded by an upstream decoder. Nested MCP dataset
JSON strings use the same decoder; overlapping flat and nested dataset keys
are still refused rather than silently overriding one another.

The stdio JSON-RPC envelope and interactive argument JSON also use strict
decoding. Stdio permits 67 container levels to account for the request,
`params` and `arguments` wrappers around a 64-level parameter object;
interactive argument objects allow 65. Tool parameters are still limited to
64 levels after extraction/merging. The stdio loop reads each line
before decoding, so the 1 MiB encoded limit is enforced on the line's text
after it is read and before JSON decoding; it does not bound the read itself.
The 100,000-value traversal budget applies after decoding, to the decoded
envelope, which is fully materialized first. Any HTTP MCP ingress must enforce an equivalent request-body
limit before parsing and then use this shared policy; depth alone is not a
request-size or work bound. Python decoder recursion/number limits are
converted to controlled errors as well.
Malformed envelope JSON returns a sanitized `-32700` parse error with null id;
a non-object or invalid request envelope returns `-32600`. A syntactically
valid envelope refused by the shared parameter policy (duplicate keys,
non-finite numbers or overflow, invalid decoded Unicode, excessive nesting, an
oversized encoded payload or a decoder number/traversal limit) returns its own
`-32001` error with a whitelisted `data.reason`, distinct from `-32602`
Invalid params, which stays reserved for an envelope that decoded cleanly but
was dispatched with a badly shaped RPC parameter (a non-string tool name,
non-object `arguments`, and the like). `-32001` and `-32600` shape refusals
both preserve a valid decoded request id when one is present; an id that is
itself malformed, non-finite or not UTF-8 encodable becomes null, as does an
id next to envelope text too ambiguous to recover one from at all. The one
exception is the `bytes` reason (the encoded line exceeds the policy's byte
limit): the whole point of that check is to refuse the line before it is ever
handed to a JSON parser, so `-32001` always returns a null id for it rather
than re-parsing an oversized line just to look for one. Unsupported
RPC parameter shapes return `-32602` without reflecting values. Stdio
continues with subsequent lines after every one of these parsing/policy/shape
refusals. Compatibility: an envelope that parsed but was rejected by this
policy returned `-32700` originally, then `-32602` once #229 told it apart
from a true syntax failure; it now returns its own `-32001` with the request
id preserved where recoverable
([#241](https://github.com/A11yDevs/acessilia-toolbox/issues/241)). Malformed
JSON remains `-32700`.
Parameter failures inside tools keep the existing `Error:` text result; CLI
uses `invalid_input` and exit code 1. REST keeps its `400 invalid_input` response
and operation cleanup.

This aligns parameter validation and stdio dispatch error handling only. Full
HTTP transport, versioned tool naming, artifact-reference and complete
structured-error parity (including JSON error content and retryability) remain
proposed in
[ADR-0027](https://github.com/A11yDevs/acessilia/blob/develop/docs/adr/0027-mcp-core-toolbox-contract.md).
Over stdio, `ToolboxError` failures during `tools/call` (including unknown
tools, #228) return a tool result preserving the request id with `isError: true`,
the existing `Error:` text content, and `_meta["io.github.a11ydevs/error"]`
(`code` and public `message`, omitting `details` and chained causes).
`ToolboxError` failures during `resources/read` return a JSON-RPC error with
`data.code`: `-32002` only for an unknown capability planning URI
(`acessilia://planning/capabilities/<id>`, #242, under MCP `2024-11-05`), and
`-32000` for operational or downstream failures while generating an existing
resource (including 404 provider errors on `acessilia://datasets`). For
upstream/internal error codes (`provider_unavailable`, `provider_timeout`,
`provider_execution_failed`, `dataset_provider_error`, `configuration_error`,
`internal_error`), the MCP boundary replaces `exc.message` with a fixed public
message and logs the original error internally so raw transport diagnostics do
not leak over MCP. Unexpected non-`ToolboxError` exceptions at the stdio
transport boundary are logged with their traceback and return a sanitized
`-32603 Internal error` preserving the valid request id so subsequent lines
continue to be served. Direct Python callers of `ToolboxMCPServer.call_tool` and
`read_resource` still receive `CapabilityNotFoundError` for unknown tools or
capability resources, receive unexpected programming exceptions unswallowed, and
must pass declared JSON argument types (`str` for `file`/`media_type`/`provider`,
`bool` for `no_cache`). Request-size/work limits for future HTTP MCP ingress,
[#243](https://github.com/A11yDevs/acessilia-toolbox/issues/243), remain
tracked separately.

The `parameters` field must contain strictly valid UTF-8 bytes in both accepted
form encodings: `multipart/form-data` and `application/x-www-form-urlencoded`.
URL-encoded values are checked after percent decoding and `+` conversion to a
space; raw UTF-8 and percent-encoded UTF-8 preserve the same text. Every repeated
occurrence must be valid; the last valid value retains the existing binding
behavior. The parser recognizes the field name used by the framework's binding,
including encoded names, so changing a name's encoding cannot bypass validation.

An omitted charset means UTF-8. If a charset is declared on the form envelope
or on a multipart parameter part's `Content-Type`, it must identify UTF-8 (aliases such as
`utf8` are accepted). Other or unknown charsets are refused even for ASCII-only
parameters, including `charset=us-ascii`; requiring one encoding is intentional.
A per-part declaration does not override an incompatible envelope.
There is no latin-1 recovery, replacement decoding or Unicode normalization.
This policy applies only to the parameter field; uploaded document bytes and
other form fields keep their existing contracts. Clients relying on Latin-1 or
replacement decoding must send UTF-8 instead, in either form encoding. The
URL-encoded bypass found during review is tracked in
[#236](https://github.com/A11yDevs/acessilia-toolbox/issues/236).

The API extra requires FastAPI 0.141.1+, Starlette 1.6.0+ and python-multipart
0.0.13+. These minimums support the tested bounded form callbacks and partial
spool cleanup on parsing errors, disconnects and cancellation. Framing, limits
and file spooling stay with the framework parser. A malformed body or unexpected
parsing exception retains the framework's sanitized 400 response; HTTP errors
such as the body-limit 413 and control exceptions are preserved. Endpoint errors
are outside that parsing boundary. FastAPI owns successful form cleanup on its
request exit stack, after request-scoped dependency teardown, including auth,
binding and parameter refusals; the wrapper never closes uploads prematurely
([#237](https://github.com/A11yDevs/acessilia-toolbox/issues/237)).

After authentication, operation scope and admission checks, parameters are
validated once before input hashing or artifact retrieval. Refused parameters
return `400 invalid_input` before provider execution. The existing `details`
object gives a safe `reason`: `object`, `duplicate_keys`, `non_finite`, `unicode`,
`charset` (unsupported wire charset), `bytes`, `depth`, `nodes`, `syntax` or a
decoder `number` limit. Syntax errors also give numeric
`line`/`column`; no raw values or field names are reflected. A preparation
refusal releases the owner's operation entry and execution slot,
allowing a corrected retry with the same identifiers. An invalid joining attempt
does not remove another request's active or retained entry. Object key order and
irrelevant whitespace still do not change request identity; array order and JSON
value types retain their meaning.

MCP and CLI now also refuse duplicate-key text, non-finite numbers/overflow,
invalid decoded Unicode and excessive nesting before execution. Direct MCP
objects additionally refuse non-string keys and Python-only values such as
tuples/bytes. Clients must send finite JSON objects; values and types of valid
objects are preserved, including escaped controls and surrogate pairs. No
MCP tool names, capability manifests, routing controls or success envelopes
change as part of this parameter-policy correction.

Compatibility: earlier unnamed requests could tolerate duplicate keys,
non-finite numbers or invalid Unicode, and nesting behavior depended on the
interpreter. Parameter text and decoded traversal now also have encoded-byte
and value budgets. Those inputs now receive 400 consistently. Valid existing objects
keep their meaning; capability schemas, cache keys and uploaded document
contracts are unchanged.

The strict wire policy also changes multipart requests previously accepted via
latin-1 recovery or a non-UTF-8 envelope charset. Clients must encode JSON as
UTF-8 and omit the charset or declare UTF-8. Valid UTF-8 text and escaped
surrogate pairs retain their meaning. Every occurrence of a multipart
`parameters` field must satisfy the wire policy; when repeated valid fields
are supplied, the existing last-value form behavior is retained.

## Execution response

``` json
{
  "status": "succeeded",
  "capability": "document.structure.extract",
  "provider": "docling",
  "artifacts": [
    {
      "artifact_id": "sha256:...",
      "media_type": "application/json"
    }
  ]
}
```

## Operation identifiers and cancellation

Capability and artifact calls may carry three optional headers:

``` text
X-Acessilia-Task-Id: <task_id>
X-Acessilia-Operation-Id: <operation_id>
X-Acessilia-Attempt-Id: <attempt_id>
```

The caller owns `task_id` and `operation_id`; the SDK creates a new
`attempt_id` per HTTP attempt. Within the same `task_id`, a duplicate
`operation_id` joins the running or retained terminal outcome only when the
complete request matches: route, resolved capability/provider bindings, input,
parameters, language and cache policy. Upload identity includes bytes, effective
filename and media type; artifact references use the canonical content id.
While a sealed identity is retained, a conflicting validated request returns
`400 invalid_input`, without running again or changing the owner's state; an
identical retry needs no additional execution slot. Preparation refusals, such as
exhausted capacity or invalid parameters, release the id. Attached retries can
receive the preparation refusal; after release, a later request can become a new
owner and needs an execution slot. Cancellation still wins.
Preparation and joins have separate process-local admission budgets; exceeding
one returns `503 provider_unavailable` without changing an existing owner.
Terminal replay is limited by entry count, serialized bytes and TTL. An oversized
response succeeds for the owner and already-attached retries but is not retained
by id. After eviction, expiry or restart, a retry can execute again.
Identifiers are 1–200 log-safe characters and require each other
(`operation_id` requires `task_id`). See [operation request identity](operation-identity.md)
for canonicalization, lifecycle and resource limits.

`POST /v1/operations/{operation_id}:cancel` requires the same task header and
answers `404 operation_not_found` for an unknown id or another task. States are
`running`, `cancel_requested`, `cancelled`, `finished` and `failed`;
`cancel_requested` is an acknowledgement, not proof that the provider stopped.
The endpoint is idempotent. Cancellation that wins the terminal transition
returns `409 operation_cancelled` to the owner and matching retries, retaining no
successful operation result. Once observed, cancellation stops subsequent
artifact/cache publication. A write already in progress may complete, leaving
shared content or cache data; publication is not rolled back. See the
[artifact publication boundary](operation-identity.md#artifact-publication-and-cancellation).
For `POST /v1/artifacts`, a cancel observed
before the store starts writes nothing; one that arrives while the store is
writing cannot undo it, because artifacts are content-addressed and shared by
every upload of the same bytes. The object is kept and the reference is not
returned. An uninterruptible provider may keep its
execution slot until it ends; the registry is process-local, so cancellation
works on the replica that owns the operation (ADR-0019 in the core
repository).

## MCP

MCP should expose capabilities as tools and descriptive/planning data as
resources.

Example tool names:

``` text
artifact_identify
document_ocr
document_structure_extract
document_convert
accessibility_mark
```

Example resources:

``` text
acessilia://capabilities
acessilia://providers
acessilia://planning/domain
```

The `acessilia://capabilities` resource returns each manifest with the same
`providers` (registered here) and `declared_providers` (bound by the manifest)
lists as the REST catalogue, plus the same `latest` flag, and each tool's
`provider` argument offers only the registered providers.

A capability published in several versions is a single tool that executes the
latest version; older versions are reachable through REST and the CLI only.
The planning resources likewise describe the latest version.

MCP descriptions should remain concise and should not duplicate
provider-specific implementation details unless needed by the caller.

## OpenAPI

The REST API should publish OpenAPI. OpenAPI is authoritative for HTTP
syntax, schemas, status codes, and authentication. It is not a
replacement for PDDL planning semantics.

## Errors

Errors should be machine-readable and distinguish:

- invalid capability request;
- unsupported media type;
- unavailable provider;
- provider timeout;
- provider execution failure;
- artifact not found;
- authorization failure;
- capability contract violation.

Errors must not leak credentials or sensitive provider internals.

Controlled S3 operation errors use the existing error envelope: configuration and
internal failures return 500, service rejections return `502 provider_execution_failed`,
and recognized availability failures retain 503. They do not all permit storage
fallback, inline success or consumer retry. See the [S3 failure policy](s3-failure-policy.md)
for the classification, readiness behavior and Core/SDK compatibility assessment.

### Provider output contracts

The executor checks normalized fresh and restored cached documents against the
manifest's output schema. `TOOLBOX_OUTPUT_VALIDATION=observe` is the initial
deployment default; `enforce` refuses invalid output with
`502 provider_output_invalid` before artifact/cache writes or return. This is a
provider-output contract violation, distinct from invalid request input and
availability. Deploy the coordinated SDK mapping before enabling enforce; it
does not retry, fail over or resend input for this code.

Authenticated `GET /v1/diagnostics/output-validation` exposes safe process-local
validation counters and the active mode. Missing/broken schemas use
`500 configuration_error`; outputs that cannot be serialized retain an internal
500 in observe. See [output validation and rollout](output-validation.md) for
cache behavior, OCR compatibility, exemptions and diagnostic privacy.

### Artifact writes: `POST /v1/artifacts`

Expected filesystem write failures (permissions, read-only storage, exhausted
space/quota or file descriptors, backend per-file limits, unavailable devices/paths,
I/O timeouts, or unsupported/exhausted publication and locking primitives) return
`503 provider_unavailable`. S3 availability failures use the same error code.
Both adapters use stable public messages. The filesystem keeps exception details
and paths in server logs. S3 operation-failure events identify the operation,
exception type, bounded classification kind, allowlisted
service code and valid numeric HTTP status without copying driver text or
tracebacks, which can contain credentials or signed URLs. S3 readiness also uses
sanitized events for bucket checks and publication failures. Embedded callers
and tests can inspect the original chained cause; routine operator logs remain
limited to safe fields. S3 configuration failures stop with `500 configuration_error`;
unexpected SDK/body failures stop with `500 internal_error`, preserving the cause
without allowing successful fallback or inline publication. The complete mapping
and compatibility assessment are in the [S3 failure policy](s3-failure-policy.md).
Local input validation retains its existing handling. Uploads
attempt their actual write; cached readiness is not a prerequisite or a
guarantee of success.

Objects and metadata publish independently. A failure after the content is
written may leave that content available; no shared content-addressed object is
deleted to roll back a failed request. With operation headers, retries still
join the retained outcome under the [request identity rules](operation-identity.md).

A backend per-file limit (`EFBIG`) is storage unavailability, not proof that the
caller exceeded the REST input limit; the latter remains `413 upload_too_large`.
Initial input seeking/hashing remains separate from backend publication and
keeps its existing error classification.

## Manual Testing

### Starting the server

```bash
# From the repository root, with docling-serve running:
export DOCLING_SERVE_URL=http://localhost:5001
.venv/bin/uvicorn "acessilia_toolbox.api.app:create_app" \
  --factory --host 0.0.0.0 --port 8002 --reload
```

The `--reload` flag watches for source changes and restarts automatically.

### Embedded application factories

Callers embedding `create_app()` or `create_gateway_app()` in Python can inject
registries directly. Passing `None` (or omitting an argument) loads the default
directory/file configured via `TOOLBOX_CAPABILITIES_DIR` and
`TOOLBOX_PROVIDERS_CONFIG`. Passing an explicitly empty registry—such as
`ProviderRegistry([])` or `CapabilityRegistry([])`—is preserved without reading
the configuration file from disk. In gateway mode, an empty provider registry
still enforces authentication, keeps the minimal route surface, and reports
`503 unhealthy` on `GET /v1/vlm/health`.

### Swagger UI

Once the server is running, open in a browser:

``` text
http://localhost:8002/v1/docs
```

Every endpoint can be exercised from the interactive Swagger UI.

### OpenAPI document

``` text
http://localhost:8002/v1/openapi.json
```

### smoke tests via curl

```bash
# Health check
curl http://localhost:8002/v1/health

# List capabilities
curl http://localhost:8002/v1/capabilities | python3 -m json.tool

# Capability detail (includes PDDL semantics)
curl http://localhost:8002/v1/capabilities/document.structure.extract | \
  python3 -m json.tool

# List registered providers
curl http://localhost:8002/v1/providers | python3 -m json.tool

# Provider health probe
curl http://localhost:8002/v1/providers/docling/health

# Extract a document
curl -X POST http://localhost:8002/v1/capabilities/document.structure.extract:execute \
  -F "file=@documento.pdf" \
  -F "language=pt-BR" | python3 -m json.tool | head -60

# Extract with a stored artifact (upload first, then reference by sha256)
curl -X POST http://localhost:8002/v1/artifacts \
  -F "file=@documento.pdf"
ARTIFACT_ID=$(curl -s -X POST http://localhost:8002/v1/artifacts \
  -F "file=@documento.pdf" | python3 -c "import sys,json;print(json.load(sys.stdin)['artifact_id'])")
curl -X POST "http://localhost:8002/v1/capabilities/document.structure.extract:execute" \
  -F "artifact_id=$ARTIFACT_ID" | python3 -m json.tool | head -30

# Retrieve a stored artifact
curl -o /dev/stdout http://localhost:8002/v1/artifacts/$ARTIFACT_ID > artifact.bin

# PDDL domain fragment
curl http://localhost:8002/v1/planning/domain

# PDDL predicates
curl http://localhost:8002/v1/planning/predicates

# PDDL action for a specific capability
curl http://localhost:8002/v1/planning/capabilities/document.structure.extract
```

### Testing without a real PDF

A minimal one-page PDF can be generated inline:

```python
python3 -c "
import struct
pdf = b'%PDF-1.4\\n1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\\n'
pdf += b'2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\\n'
pdf += b'3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842]'
pdf += b'/Contents 4 0 R /Resources<< /Font<< /F1 5 0 R>>>>>>endobj\\n'
pdf += b'4 0 obj<< /Length 44 >>stream\\nBT /F1 24 Tf 72 760 Td(Teste)Tj ET\\nendstream\\nendobj\\n'
pdf += b'5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\\n'
pdf += b'xref\\n0 6\\n0000000000 65535 f \\n'
for i, o in enumerate([1,2,3,4,5]):
    pdf += b'%010d 00000 n \\n' % (o,)
pdf += b'trailer<< /Size 6 /Root 1 0 R >>\\nstartxref\\n%d\\n%%%%EOF\\n' % len(pdf)
open('/tmp/teste.pdf', 'wb').write(pdf)
print('/tmp/teste.pdf criado')
"
```

Then extract it:

```bash
curl -X POST http://localhost:8002/v1/capabilities/document.structure.extract:execute \
  -F "file=@/tmp/teste.pdf" \
  -F "language=pt-BR" | python3 -c "
import sys,json
r = json.load(sys.stdin)
print('capability:', r['capability'])
print('provider :', r['provider'])
print('elements :', [(e['type'], e['text']) for e in r['document']['elements']])
print('cache_key:', r['provenance']['cache_key'][:30] + '...')
"
```

### Testing error handling

```bash
# Invalid media type
curl -X POST http://localhost:8002/v1/capabilities/document.structure.extract:execute \
  -F "file=@/tmp/teste.zip;type=application/zip"

# Unknown capability
curl http://localhost:8002/v1/capabilities/speech.synthesize

# Unknown provider
curl http://localhost:8002/v1/providers/mineru
```

### Stopping the server

Press `Ctrl+C` in the terminal running uvicorn, or close the terminal
session.

## MCP Manual Testing

The toolbox is also available over the Model Context Protocol (MCP) via
a stdio transport server.

### Starting the MCP server

```bash
python scripts/mcp_server.py
```

This starts listening for JSON-RPC 2.0 messages on stdin. Most MCP
clients communicate this way.

### Interactive mode

```bash
python scripts/mcp_server.py --interactive
```

This starts a REPL for manual exploration:

```
=== Acessilia Toolbox MCP Server ===
Server: acessilia-toolbox v0.1.0

=== Tools ===
  document_structure_extract
    Extract the logical and visual structure of a document...
    - file: File path to the document (or artifact_id for stored content)
    - media_type: MIME type of the file (e.g., 'application/pdf')
    - provider: Provider ID: docling
    - parameters: Provider-specific parameters as a JSON object

=== Resources ===
  acessilia://capabilities
    Available Capabilities: All capabilities exposed by the toolbox
  acessilia://providers
    Registered Providers: All registered providers and their capabilities
  acessilia://planning/domain
    PDDL Domain Fragment: PDDL domain fragment for planning
  acessilia://planning/predicates
    PDDL Predicates: Available predicates for planning
  acessilia://planning/capabilities/document.structure.extract
    PDDL Action for document.structure.extract: PDDL action fragment

=== Interactive Testing ===
Commands:
  tools                        List tools
  resources                    List resources
  read <uri>                   Read a resource
  call <tool> <json args>      Call a tool
  quit                         Exit
```

### Testing with curl (stdio transport)

Since MCP uses stdio, you can test by piping JSON-RPC requests:

```bash
# List tools
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | \
  python scripts/mcp_server.py | python3 -m json.tool | head -30

# List resources
echo '{"jsonrpc":"2.0","id":1,"method":"resources/list","params":{}}' | \
  python scripts/mcp_server.py | python3 -m json.tool | head -20

# Read the PDDL domain
echo '{"jsonrpc":"2.0","id":1,"method":"resources/read",
  "params":{"uri":"acessilia://planning/domain"}}' | \
  python scripts/mcp_server.py | python3 -c "
import sys,json
print(json.load(sys.stdin)['result']['contents'][0]['text'])
"

# Extract a document (call a tool)
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call",
  "params":{"name":"document_structure_extract",
  "arguments":{"file":"/tmp/sample-report.pdf","media_type":"application/pdf"}}}' | \
  python scripts/mcp_server.py | python3 -c "
import sys,json
r = json.load(sys.stdin)
for item in r['result']['content']:
    print(item['text'][:500])
"
```

### Testing with Claude Desktop or any MCP client

```bash
# Add to your Claude Desktop config (claude_desktop_config.json):
# {
#   "mcpServers": {
#     "acessilia-toolbox": {
#       "command": "python",
#       "args": ["/path/to/acessilia-toolbox/scripts/mcp_server.py"]
#     }
#   }
# }
```

Or use the `mcp` CLI tool:

```bash
pip install mcp
mcp run scripts/mcp_server.py
```

### Testing with the mcp CLI inspector

```bash
pip install mcp
mcp dev scripts/mcp_server.py
```

This opens an interactive inspector in the browser where you can browse
tools, call them, and inspect resources. Ensure `DOCLING_SERVE_URL` is
set in the environment before starting.

### Upload and capacity errors

- HTTP **413**: the request body exceeds the 201 MiB limit (200 MiB upload plus 1 MiB multipart overhead), or an input exceeds the in-memory limit of a provider or storage adapter that requires bytes. Reduce the input or use a streaming provider. A capability may also publish a tighter limit of its own, reported with a distinct stable code: `pdf.render@3` refuses an effective binary payload above 32 MiB with `payload_too_large` before the cache and the provider, at any size above its ceiling, while `upload_too_large` stays the deployment barrier described here.

PyMuPDF operations (`pdf.split`, `pdf.render`, and `document.text.spans`) and
`media.inspect` accept seekable streams and keep the 200 MiB upload limit, with
one scoped exception: `pdf.render@3` is validated before the execution cache, so
its input is read into memory under its own 32 MiB ceiling. Other in-process
providers such as `homr` and `qwen3-vl-8b`, image auto-rotation, and legacy
storage adapters require the entire input in memory. Those paths accept at most
64 MiB by default; `TOOLBOX_MAX_IN_MEMORY_INPUT_BYTES` changes the limit to a
positive number of bytes. This is an input-size compatibility limit for those
byte-based paths. Size it together with execution concurrency and available
memory. The limit bounds the input allocation, not decoded images, models,
outputs, or total process memory.

Edge and Piper text-to-speech adapters require complete UTF-8 text as bytes.
For `audio.synthesize`, the executor materializes uploaded streams within this
same limit before synthesis; oversized byte or stream inputs return 413.
Caller-owned input streams remain open. This fixes the earlier declaration
that incorrectly forwarded a stream directly to these byte-only decoders.
- HTTP **503**: execution capacity is exhausted or a required provider/dependency is unavailable. Retry capacity failures after load decreases; check provider health and installation for unavailable dependencies.
