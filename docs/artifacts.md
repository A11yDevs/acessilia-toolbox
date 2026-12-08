# Artifacts, Storage, and Cache

## Principle

The Toolbox is stateless even when it accesses stateful providers.

MinIO, S3, filesystem storage, Valkey, or Redis may retain data. The
Toolbox only mediates explicitly requested operations.

## Artifact references

Prefer references over repeatedly transferring large blobs. The published
reference is `artifact/reference@1` (`schemas/reference@1.json`, `$id`
`urn:a11y-devs:schema:reference:1.0.0`; ADR-0015 in the Acessilia core):

``` json
{
  "artifact_id": "sha256:8a3f...",
  "digest": "sha256:8a3f...",
  "media_type": "application/pdf",
  "size": 2849321,
  "store": "s3"
}
```

- `artifact_id` is always canonical (`sha256:` and 64 hex digits). The routes
  still accept an id without the prefix.
- `digest` equals `artifact_id`. The schema cannot say so (Draft-07), so the
  only producer, `reference_of` in `core/artifact.py`, guarantees it.
- `store` names the backend that served the reference (`s3`, `filesystem`,
  ...), never the `failover` wrapper. It does not identify a deployment and is
  not used to route a download. `null` means the response claims no
  available, verified storage location; it is not proof that the artifact
  does not exist.
- `scope` and provenance come in `artifact/reference@2`
  ([#146](https://github.com/A11yDevs/acessilia-toolbox/issues/146)).

Where each shape is served:

| Route | Shape |
|---|---|
| `POST /v1/artifacts` | `artifact/reference@1`, the output `artifact.store` declares |
| `GET /v1/artifacts/{artifact_id}/metadata` | the stored record (`ArtifactRef`): it also has `uri`, `storage_backend` and `filename` |
| the `artifacts` of an execution result | the stored record, as cached with the result |

The upload route's change is listed in the [0.3.0 compatibility notes](release-notes-0.3.0.md).
The record keeps `uri` and `filename`: the download's `Content-Disposition`
and execution by artifact id use the filename. Records written before
`reference@1` are read as they are; the reference is a projection of them.
Public responses should avoid exposing storage credentials. Presigned URLs
may be used when appropriate.

Calls with an operation id also follow [operation request identity](operation-identity.md):
upload retries must match bytes, filename and media type; execution retries by
reference match the canonical artifact id without downloading it again.

## Content-addressable storage

Where practical, derive immutable artifact identity from content:

``` text
SHA-256(content) -> artifact_id
```

Benefits:

- deduplication;
- cache keys;
- provenance;
- integrity checking;
- reproducibility.

Logical metadata and user-facing filenames should be separate from
immutable content identity.

## MinIO

MinIO is a provider for artifact capabilities, not internal Toolbox
state.

Suggested capabilities:

``` text
artifact.store
artifact.retrieve
artifact.exists
artifact.delete
artifact.presign
```

The same contract could later be implemented by S3, Ceph, or local
filesystem storage.

If MinIO is unavailable during a write with an eligible availability failure
(timeout, communication or recognized service outage),
`TOOLBOX_ARTIFACT_FALLBACK_MODE` decides what happens. With the default
`disabled`, the write fails with provider unavailability (HTTP 503) instead of
creating an object on one replica's private disk; inline-only results are still
returned, without a persisted location. `local` (single instance) and `shared`
(a filesystem mounted on every replica) store the artifact on the filesystem
instead. Reads search the backup for missing objects or classified availability
failures in every mode. Credential, permission, configuration, service-rejection
and internal failures stop instead of becoming successful fallback. See the
[S3 failure policy](s3-failure-policy.md) for classification and consumer compatibility.
If an eligible availability failure prevents the read and the artifact is
absent from the filesystem, report provider unavailability. Artifacts stored
on the filesystem are not copied back to MinIO automatically. Without a
configured MinIO, the filesystem is the primary store in every mode. See
[installation](installation.md#artifact-fallback-and-multiple-replicas).

The S3 client uses a 3-second connection timeout, a 5-second read timeout,
and one attempt per operation, so an unresponsive primary can yield to the
filesystem before the client's 30-second request timeout. These are socket
timeouts, not a total deadline for transferring large artifacts. If the
filesystem cannot be initialized, the Toolbox logs a warning and continues
with the available S3 store.

The filesystem root is `/tmp/acessilia-toolbox-artifacts`. Docker Compose
mounts a named volume there to retain artifacts across container recreation.
Without a mount, files in `/tmp` are temporary. Replicas on different hosts
need the same persistent shared filesystem at this path. Set
`ARTIFACT_FALLBACK_SOURCE` to the host path of that shared mount in each
Compose deployment; the default named volume only covers one host.

Metadata is published from a complete temporary file. Filesystems without hard
links use atomic rename under a per-artifact advisory lock to preserve the first
upload's metadata. The shared mount must propagate these locks across hosts
(for example, SMB on Linux 5.5 or later, with remote locking enabled). The empty
`.meta.json.lock` sidecars remain in place so writers always lock the same file;
the lock itself is released when the writer closes the file or exits.

## Cache

Cache should be external and replaceable.

A deterministic execution cache key should include at least:

``` text
input fingerprint
+ capability ID/version
+ provider ID/version
+ normalized parameters
+ relevant model/configuration versions
```

Large cached results may be stored in object storage, with a fast cache
containing only metadata or artifact references.

Providers that produce files, such as `document.export.pdf_ua` and
`document.export.docx`, return them as
binary outputs. The executor writes each one to the artifact store and lists its
reference in `artifacts`; neither the response nor the cached result carries
the bytes. Before serving such a result from the cache, the executor checks that
the stored objects still exist and executes again when one is missing.

## Provenance

Execution metadata should include:

- input artifact fingerprints;
- capability and version;
- provider and version;
- normalized parameter fingerprint;
- timestamps/duration;
- output artifact fingerprints;
- relevant model/configuration versions.

Updating a provider must not silently reuse incompatible cached results.
