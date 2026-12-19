# S3 operation failures and recovery boundaries

The Toolbox classifies storage operation failures; the Core/SDK decides whether
to retry, change endpoint or resend input. A `503` is not a general promise that
an error is temporary. This policy fixes the broad S3 exception conversion
described in [#215](https://github.com/A11yDevs/acessilia-toolbox/issues/215), using
existing error codes and response envelopes.

## Classification

Only real Botocore `ClientError` instances (including generated subclasses) are
interpreted as service responses. A Python exception with a `response` attribute
is not sufficient: a `TypeError` must not become a missing object, conditional
conflict or successful filesystem failover.

| Failure | Public operation error | Automatic store fallback |
|---|---|---|
| Endpoint/connection/proxy failure, SDK streaming/incomplete-read failure | `503 provider_unavailable` | Existing write policy and backup-read rules apply. |
| Recognized connection/read/request timeout | `503 provider_unavailable` | Same availability policy; diagnostic kind is `timeout`. |
| Throttling/rate limit, recognized service outage or service HTTP 5xx | `503 provider_unavailable` | Same availability policy; no new retry loop. |
| Conditional conflict (`409`, `ConditionalRequestConflict`, `OperationAborted`) or precondition (`412`, `PreconditionFailed`) | `503 provider_unavailable` when bounded recovery is exhausted | Conditional PutObject keeps its existing bounded retry/winner lookup; other operations follow the availability policy. |
| Credentials, permissions, signing, bucket/endpoint configuration, SDK argument/configuration validation, TLS configuration | `500 configuration_error` | Stops; no backup read/write or inline success. |
| Service rejects an invalid request, or an otherwise unclassified service rejection | `502 provider_execution_failed` | Stops; no automatic backup or inline success. |
| Python bugs, malformed responses, generic local `OSError`, unclassified SDK failures | `500 internal_error` | Stops; no automatic backup or inline success. |
| Known missing-object response during a read/lookup | `404 artifact_not_found`; `exists` returns false | Existing missing-object backup search applies. |
| Generic/unrecognized 404 from a bucket-level check (readiness's `HeadBucket`) | `500 configuration_error` | Stops; no automatic backup or inline success. |
| Locally invalid artifact id or exceeded bounded-copy limit | Existing `400 invalid_input` | No fallback. |
| Control exception (`KeyboardInterrupt`, `SystemExit`, cancellation) | Propagates to its owning runtime | No normalization or fallback; owned bodies still close. |

S3 timeouts intentionally retain their established storage-availability 503
mapping instead of changing inline-publication and fallback behavior to the
generic 504 timeout path. Configuration failures concern the Toolbox's storage
credentials/permissions, not the caller's Toolbox API-key authentication. Known
permanent service codes take precedence over a
contradictory generic status: `AccessDenied` remains configuration failure even
if a response reports 503. `NoSuchBucket` is configuration failure, not a missing
artifact. Classification is operation-aware for this one ambiguity: `HeadBucket`
has no object that can be missing, so a generic/unrecognized 404 there (a code
or status botocore cannot map to a more specific failure) means the bucket
itself is absent or misconfigured and is reported as `500 configuration_error`.
The same generic 404 on `HeadObject`/`GetObject` keeps its missing-object
meaning; `exists` still returns false and reads still raise
`artifact_not_found` only for recognized missing-object codes.

Invalid S3 requests are service rejections rather than automatically
blaming the public caller; local input validation still uses `invalid_input`.
REST callers already received `400 invalid_input` for an invalid artifact id;
embedded `ArtifactStore` callers that bypass that validation now also get the
local `invalid_input` error instead of an S3 availability classification. This
is a classification correction, not a new public code or envelope.

Conditional publication keeps its bounded recovery: `PreconditionFailed`/412
returns the first publisher's metadata. If that object disappears between the
conditional write and the metadata lookup, the write is treated as a bounded
publication race, retried within the same three-attempt budget with stream
rewind, and reports the controlled 503 write error when exhausted instead of a
read 404. `ConditionalRequestConflict`/409, `OperationAborted` and an otherwise
unknown service code with HTTP 409 get at most three bounded attempts; an
unknown code with HTTP 412 follows the first-publisher path. Known permanent
codes keep precedence over contradictory 409/412 metadata, so `AccessDenied`
remains a configuration failure and `InvalidRequest` remains a service
rejection. Only genuine service exceptions enter those paths. The client still
has a 3-second connection timeout, 5-second read timeout
and one total SDK attempt per call. These are socket limits, not a total transfer
deadline. No generic retry policy or new service is introduced.

## Readiness and availability

The write probe caches both availability and private fallback eligibility for
five seconds. It may announce a secondary write backend only when the primary
failed with an eligible availability error and the configured `local`/`shared`
policy permits it. Permission/configuration/programming failures cannot make
readiness green through a healthy secondary. The public readiness schema and
`write_unavailable` diagnosis stay unchanged; `/ready` returning 503 is a readiness
verdict, not the error classification of an artifact request.

Missing objects and recognized outages can still use backup reads in every
write-policy mode. Inline-only capability results remain usable during eligible
storage outages; configuration, request and internal failures are surfaced
instead of being hidden behind inline success. No stored object is deleted or
rolled back as part of classification or cancellation. Startup selection when
S3 is absent/unconfigured and filesystem-only deployments retain their existing
factory policy; this document concerns runtime operations and probes.

Deployments that previously relied on `local`/`shared` fallback after S3
`AccessDenied` or another permanent failure now stop and remain unready. Correct
the bucket/credentials/permissions; to use filesystem writes as the intended
primary, configure a filesystem-only store. A fallback mode does not override
the failure classification.

## Diagnostics and consumer compatibility

Execution-cache artifact verification also preserves the classification:
configuration, rejected-request and internal failures propagate before another
provider execution. Only missing/malformed cached references are treated as
invalid entries, alongside the existing explicit availability policy. The
regression in [#234](https://github.com/A11yDevs/acessilia-toolbox/issues/234) covers
hot inline/by-reference caches, provider call counts and unchanged cached data.

Routine messages contain the operation, exception type, bounded classification
kind, allowlisted service code and a validated numeric status. They contain no
driver message, URL, bucket/key, request id, credential or traceback. Public
errors use generic operation messages. The original exception remains chained
for deliberate debugging; routine upper layers must not print that cause chain.
Readiness, fallback and inline-publication logging are tested with private markers
in the underlying exception and metadata. Unclassified Python errors are exposed
as controlled internal failures, preserving the cause without treating them as
availability failures.

No new public code, capability version, schema or SDK dependency is added. The
SDK's existing transport maps 500 to a plain error and preserves
`502 provider_execution_failed` as non-availability failure; neither triggers its
availability retry/failover loop. Core's artifact-upload degradation catches only
timeout/unavailability failures, so these permanent/internal failures stop before
direct-input resend. End-to-end tests exercise both decisions over real HTTP
against the immutable Core/SDK revision `d8751d03c5e8eaf55080463a4311893536a3f7f8`
already used by Toolbox CI, including a positive communication-failure recovery.
The current SDK/Core error-handling paths were also inspected for compatibility;
the consumer retains ownership of recovery decisions.

## Characterization evidence

Local characterization used Boto3/Botocore 1.44.11, real `ClientError` and generated
`NoSuchKey`, `Stubber` service responses and real `StreamingBody` translation of
read-timeout and truncated-body failures. Fixtures now use service exception
classes instead of generic exceptions with response-shaped attributes. Tests
cover writes, streamed writes, reads, bounded copies, metadata/exists, conditional
publication (including `OperationAborted`, generic 409/412 statuses, post-412
disappearance and permanent lookup failures), readiness/cache recovery and
SDK/Core HTTP attempts. This is local
fault injection, not a production incident or a live MinIO certification.

Upstream references:

- [Boto3 error handling](https://docs.aws.amazon.com/boto3/latest/guide/error-handling.html)
  distinguishes client exceptions from service `ClientError` responses.
- [S3 error responses](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ErrorResponses.html)
  defines the service codes; Toolbox translation and consumer recovery are the
  separate policy above.
