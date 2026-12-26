# Production Toolbox deployment

Production uses `docker-compose.production.yml`, never the staging Compose or
staging updater. The default deployment directory is `/opt/acessilia/toolbox`;
the core has its own configuration and data under `/opt/acessilia/core`.
The Compose project remains `acessilia-toolbox-production`, preserving existing
named volumes when adopting this configuration on VM1.

## Configuration and isolation

- `.env` holds runtime secrets. `TOOLBOX_API_KEY` must match the core's key.
  `VLM_API_KEY` must match the model-host gateway's **TOOLBOX_API_KEY**, not the
  gateway's upstream model key. Generate independent production credentials;
  do not copy the staging Toolbox key or MinIO credentials.
- `.deploy.env` holds the separately approved digest of every image. The initial
  example records the complete image set validated during the VM1 0.2.0 migration
  (Toolbox source `34802e44109f0324d16428d780dbedee0f7984ab`). These are an explicit
  baseline, not an instruction to follow a release tag or rebuild all images.
  On every re-pin, record the source revision, deployed digest of each image,
  release tag, digest published for that tag, acceptance date and test evidence
  in the deployment inventory. The `34802e4` baseline and the future `v0.2.0`
  merge/tag build are distinct artifacts; do not label them equivalent without
  recorded evidence. Keep the tagged digest unset until it has been resolved.
- Every registered provider states its `version`, and it must satisfy the
  capability manifests (`docs/capability-model.md`, Provider versions, #190).
  A custom provider file that omits it, or pins a version below a manifest's
  minimum, now fails at startup with `configuration_error`.
- The production registry omits unused Nougat and Audiveris providers and their
  services. All retained services have `*-production` names. No host ports are
  published, including the Toolbox API, sidecars, MinIO and Valkey.
- Only the Toolbox joins the external `acessilia-production-backplane` network
  (override `PRODUCTION_TOOLBOX_NETWORK` in `.deploy.env` to match the core), with
  alias `toolbox-production`. The core uses `http://toolbox-production:8002`.
  Providers, cache and object storage stay on the private project network.
- The VLM endpoint must be the authenticated gateway's `/v1/vlm` route. On the
  model host, bind the model to loopback and run exactly one gateway process with
  `VLM_MAX_CONCURRENCY=2`, matching the model's two parallel slots. The local
  Toolbox limit of four does not replace that shared global limit.

## Fixed adapter identity migration

Before promoting an image with the #211/#218 identity checks, migrate every
externally maintained or mounted provider registry, even if the affected
provider is not called. The full API and gateway reject an inconsistent fixed
identity during startup; exact equality is intentional.

| Provider | Legacy spelling | Required adapter identity |
|---|---|---|
| `pure-text`, `pure-code`, `pure-accessibility`, `pure-chem` | `1.0` | `1.0.0` |
| `pure-media-inspect` | `1.1` | `1.1.0` |
| `homr` | `0.1` | `0.1.0` |
| `docstruct-text` | `1.1.0` | `1.1.1` |

`docstruct-text` 1.1.1 is a cache-identity change, not a contract change: its
capabilities, manifests, schemas and the published contract are unchanged, and
the manifests still bind it to `1.0.0+` and `1.1.0+`. The descriptor must
nevertheless state exactly `1.1.1`; a mounted registry that still pins `1.1.0`
fails the same exact-identity startup check and must be updated before rollout.
The bump also makes every `docstruct-text` cache entry written by any build
before it unreachable, across both of its capabilities; it says nothing about
other providers, whose cache identity is unchanged.
`document.text.repair_unicode` results computed before the `table_ast` depth
limit ([unicode repair](unicode-repair.md)) are recomputed on demand, and that
recomputation now rejects an over-deep `table_ast` as `invalid_input` (400,
reason `depth`); `document.text.normalize` entries cold-start for the same
reason. No cache flush is required.

1. Inventory the actual `TOOLBOX_PROVIDERS_CONFIG` and mounted files in each
   deployment. Back up the previous image digest and matching configuration
   together. Do not replace credentials, endpoints or optional-provider choices.
2. Set the exact identities above, including an omitted version. A descriptor
   claiming another implementation version requires investigation, not silent
   rewriting. Regenerate repository profile files with
   `scripts/derive_providers_config.py`; migrate external files deliberately.
3. In the candidate image and the intended environment, validate the actual
   full-API capability/provider files with `catalogue.load_catalogue`. For a
   gateway, validate registered fixed identities with
   `check_catalogue(CapabilityRegistry([]), providers)`. These checks require no
   sidecar probes and do not establish remote engine/model identity. Then verify
   the intended REST/MCP or gateway service starts and run its acceptance checks.
4. Record the configuration revision/hash, candidate image digest, startup and
   acceptance evidence in the deployment inventory before reopening traffic.
   Keep the previous image/configuration pair for rollback, and repeat startup
   and acceptance checks after restoring that pair.

Repository CI validates the committed configurations. Externally maintained
production files require their own migration and verification before rollout.

## Prepare without starting services

Run as the deployment user with Docker access, from a reviewed checkout:

```bash
umask 077
mkdir -p /opt/acessilia/toolbox
# New installation only: do not overwrite any existing file or credential.
cp -n docker-compose.production.yml /opt/acessilia/toolbox/
cp -n deploy/providers-config.default.yaml /opt/acessilia/toolbox/providers-config.yaml
cp -n deploy/production/runtime.env.example /opt/acessilia/toolbox/.env
cp -n deploy/production/deploy.env.example /opt/acessilia/toolbox/.deploy.env
chmod 600 /opt/acessilia/toolbox/.env /opt/acessilia/toolbox/.deploy.env
```

Fill secrets and `VLM_SERVE_URL` privately. Check all image digests against the
approved inventory. On an existing installation, back up the current files and
compare them with these templates; preserve keys, provider settings, volume
names, image digests and the Compose project. The migration's out-of-repository
VM1 package is the baseline for these versioned files, not another production
installation to run beside it. Adopting the templates is a separate manual
change; this PR does not change running containers or timers.

```bash
./scripts/production-update.sh --check
```

This resolves the real Compose configuration and rejects tags, wrong container
identities, missing secrets, raw-model URLs, published ports, missing aliases,
and deployment credentials injected into the Toolbox. It does not prove that a
secret is valid or that an upstream service is reachable. It never starts a
service. Do not print resolved Compose JSON because it contains credentials.

Create the external network once if it does not already exist:

```bash
docker network inspect acessilia-production-backplane >/dev/null 2>&1 ||
  docker network create --driver bridge acessilia-production-backplane
```

## Explicit promotion and acceptance

The old production wrapper tracked `main` through the staging updater and
looked for a container that its Compose never created. It is replaced with
manual digest promotion: **no arguments now means check only**. Disable any
legacy production timer before adopting it; no timer is installed or enabled by
this workflow. `PRODUCTION_DIR` can select another deployment directory. The
gateway is deployed separately and is never updated by these commands.

1. Suspend new submissions in every environment using this Toolbox and drain
   queued **and running** jobs. A health queue size of zero alone is insufficient.
2. Back up configuration, the previous complete digest inventory and persistent
   volumes consistently before changing the stack. Retain the old images. Size
   disk and RAM using actual documents; first-use models may download to volumes.
3. Review the complete `.deploy.env` image set and runtime/registry changes.
4. Run `./scripts/production-update.sh --apply`. It validates, pulls the full
   pinned image set, runs Compose with `--wait` targeting only long-running
   services (the successful initializer is handled through its dependency),
   checks every running image ID
   and service health, and probes Docling, MinerU, Piper and the authenticated VLM chain.
5. Test a representative document in dual fusion, required exports, interfaces,
   e-mail, retained download links and expired-link rejection before reopening
   traffic. Health is not a substitute for this acceptance.

CI exercises this activation command with real disposable containers and
Compose v5.3.1, the version reported on VM1: successful initialization, repeated
activation and a failing initializer. This checks Compose lifecycle behavior;
it does not replace full `--apply` and document acceptance of the approved
production image set. Errors identify the failed service/inspection and go to
stderr; Compose configuration stderr remains suppressed because it may contain
credentials.

A failed pull leaves the running containers unchanged. A failed activation or
post-start probe can leave **new containers running**: keep traffic suspended,
inspect actual state and follow manual rollback. There is no automatic data
restore, success cache, image pruning or volume deletion. To roll back, restore
the previously approved configuration/image set and compatible persistent data
from the offline backup when necessary; verify dependencies before reopening
traffic. Never reopen direct model access as a rollback shortcut.

## MinerU 4 sidecar migration

The Toolbox adapter now calls MinerU 4's `/v1/file_parse` and `/v1/health`
routes and expects `mineru-kit api-server --tier basic`. A MinerU 2.1 sidecar
cannot serve those routes. The registry probes `/v1/health` instead of
`/openapi.json`: MinerU 4 can still expose the OpenAPI document when
`MINERU_API_ENABLE_FASTAPI_DOCS` is enabled, but optional documentation is not
a protocol or readiness signal. Promote the Toolbox image,
`deploy/providers-config.default.yaml` and `docker-compose.production.yml`
together.

- Re-pin `PRODUCTION_MINERU_IMAGE` to the digest of the MinerU 4.0.12 CPU image
  approved for production. Do not reuse the 0.2.0 baseline digest: it is
  MinerU 2.1.
- The new cache layout is `mineru-models:/home/mineru/.mineru` plus the Hugging
  Face cache. Existing ModelScope contents are unused; retain them until the
  rollback window closes, and provision disk and network access because the
  first start downloads the MinerU 4 models again.
- The Compose service runs `mineru-kit api-server --tier basic`, uses
  `MINERU_MODEL_SMALL_BACKEND=onnx` on CPU and probes `/v1/health`.
- Run the normal suspended-traffic acceptance for structure extraction, layout
  and OCR, including a partial page range. Health alone does not prove that the
  models loaded.
- Rollback requires the previous Toolbox image, the previous MinerU sidecar and
  the previous provider registry together. Restoring only one side leaves an
  incompatible protocol.

## Piper speech sidecar

Piper is the primary provider of `audio.synthesize`
([audio-synthesize.md](audio-synthesize.md)). Nothing falls back to `edge-tts` when it fails:
the job reports the MP3 as unavailable, and the text stays on the server.

- `PRODUCTION_PIPER_TTS_IMAGE` has no approved digest in the example, and the check refuses the
  stack until it is set. The voice is inside the image and the service has no volume, so the
  digest covers the model too.
- An existing installation also needs the new `docker-compose.production.yml` and a
  `providers-config.yaml` with the `piper-tts` provider. `PIPER_TTS_URL` must stay
  `http://piper-tts:5012`; the check refuses any other address.
- The service becomes healthy only after the default voice spoke in that process, so
  `--apply` stops when the model cannot be used.

Acceptance, first in staging and then in production, with a job of the Core that asks for the
MP3 (a call to the sidecar alone does not prove the chain):

1. The job finishes without a warning about the MP3.
2. The downloaded file is not empty, is `audio/mpeg` and plays to the end.
3. The result of `audio.synthesize` names `piper-tts` as its provider, and its `toolchain` has
   the expected `default_voice_sha256` and `default_voice_config_sha256`, the ones that
   `docker/piper-tts.Dockerfile` pins.
4. With `piper-tts` stopped, a job reports the MP3 as unavailable and still delivers the other
   formats. Do this one in staging only.

Record the digest, the voice's SHA-256 and the evidence in the deployment inventory.

## Staging and BHS closure

Staging keeps its authenticated Toolbox API reachable by the core; auxiliary
ports now bind to `127.0.0.1` for local diagnostics only. Containers still use
Compose DNS to reach sidecars, MinIO and Valkey. For remote diagnostics, use an
SSH tunnel rather than publishing unauthenticated services on every interface.

Merge both the Toolbox release into `main` and its sync PR into `develop` with
**Create a merge commit**, never squash/rebase. Cleanup checks that the current
release head is in both branches and in the recorded main merge before tagging
or deleting anything; older merged PRs do not prove that later fixes arrived.
Synchronize these fixes before closing the core release. Switch staging to
`develop` **before** `bhs finish --cleanup` deletes the release/sync branches.
The resulting tag and image publications do not promote production: retain its
approved digests until a separate acceptance and manual promotion. Resolve
sync conflicts on `chore/sync-release-0.2.0`, never by merging `develop` into the
release. Production deployment fixes added during closure must also reach the
sync branch through the reviewed release-fix PRs.
