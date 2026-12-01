# Callout normalization

The normalization builder delegates callout grouping to
`docstruct.regions.grouping.find_callout_groups`. The library returns member
IDs without merging or mutating elements. The Toolbox applies its existing
manifest IDs and metadata, including demoting a heading used as a callout title.
PyMuPDF extractions continue to skip this step.

The non-merging profile keeps the existing thresholds: three elements for an
automatic group, an indentation of at least 8 units or 1.5% of the main text
band, a maximum vertical gap of 28 units and at least 55% horizontal overlap.
These values are passed explicitly as `CALLOUT_OPTIONS`; they do not depend on
future library defaults. Known titles need only two elements. Lists only join a group opened by a
heading, known title or mostly uppercase title.

Default known titles are data in the packaged
[`callout-titles.json`](../src/acessilia_toolbox/core/normalization/callout-titles.json).
They preserve the previous multilingual vocabulary. A Python caller can pass
`known_titles=frozenset({...})` to `build_processing_manifest` to replace it,
or `known_titles=frozenset()` to disable title vocabulary matching. `None`
loads the packaged defaults once per process as an immutable set. The library
normalizes whitespace and case.
This is a builder configuration, with no new REST/MCP parameter or contract.

The neutral migration is characterized by 72 inputs recorded from the previous
builder and the eleven hashes in `callout-fixture-hashes.json`, preserved as
historical evidence. The coordinate correction is a separate behavioral change
tracked by [#191](https://github.com/A11yDevs/acessilia-toolbox/issues/191).
Ten document outputs remain identical; dataset manifest 003 intentionally changes
45 elements on pages 4, 5, 6, 9, 15, 17, 20, 23, 35 and 38. Only its corrected
hash and affected element IDs are added in `callout-coordinate-corrections.json`;
the original hash and every provider fixture remain untouched.

Five snapshots are mandatory in the unit suite: missing files fail, and an
inventory assertion verifies that snapshot 001 actually groups elements.
Mandatory geometry tests exercise known-title and automatic groups in both
origins, including a self-contained excerpt of dataset 003 page 35. That page's
former 13-member `callout-auto-000474` is replaced by the four-member advertisement
`callout-auto-000476`; the unrelated exercises are no longer in that group.
These regressions need no dataset checkout or live provider.

The six full dataset manifests are optional, run in
`tests/snapshot/test_callout_dataset_parity.py`, and report explicit skips if the
dataset is not initialized. Once initialized, missing files fail. Keeping these
optional cases outside the mandatory unit suite preserves the CI gate that
rejects skipped unit tests. Replay removes old callout annotations before
inference and checks complete element-output hashes.

## Coordinates and incomplete geometry

The adapter selects the first bounding box on the element's own page and calls
`docstruct.geometry.OrientedBox.top_left`. Page dimensions and coordinates must
share the provider's units; the distance threshold is not rescaled. For a page
of height `H`, BOTTOMLEFT becomes `(left, H - top, right, H - bottom)`. All
comparisons on a page therefore use one frame, including mixed origins. The
manifest's original coordinates and origin are preserved.

- Valid TOPLEFT boxes need no page height.
- BOTTOMLEFT requires the matching finite positive page height. Missing or
  unusable height disables geometric inference for that element.
- UNKNOWN origins, missing page/provenance and invalid/non-finite/zero-area
  boxes provide no grouping geometry. The origin is never inferred silently.
- Content and provider provenance remain available even when no group is inferred.

Pure conversion and numerical validation live in docstruct. Finite-value
hardening is tracked by [acessilia#985](https://github.com/A11yDevs/acessilia/issues/985).

## Cache and provenance

A geometry correction can change a result while provider versions stay the same.
For capabilities declaring `artifact/structured-document@1`, the existing
`model_versions` map now also records `toolbox.normalization`,
`toolbox.normalization.config` and `toolbox.docstruct`. The map enters the cache
key before lookup: the policy revision, explicit thresholds, packaged title
vocabulary and library version all bind the result. Old structural entries are
bypassed; unchanged new results remain reusable. Unrelated output schemas keep
their previous cache keys, and no global cache flush is required.

Callout IDs retain the first member's globally unique builder `reading_order`.
Reordering elements can therefore change group IDs.

## Provider group boundary

Existing-group protection applies to `callout_id` already present on a manifest
element before grouping. It does not promise to import arbitrary provider
metadata. The current paths have different contracts:

| Input path | Group metadata behavior |
|---|---|
| [Docling](../src/acessilia_toolbox/providers/docling_document.py), [MinerU](../src/acessilia_toolbox/providers/mineru_document.py) and [Nougat](../src/acessilia_toolbox/providers/nougat_document.py) item facades | Expose content, provenance and available hierarchy information to the builder; Docling also supplies parent references, while MinerU and Nougat return none. No authoritative callout membership mapping is defined. |
| [TeleOCR items](../src/acessilia_toolbox/providers/teleocr_document.py) | Supply rotation and confidence availability in `normalization_metadata`; these are observations, not group IDs or membership. |
| [Docling layout](../src/acessilia_toolbox/providers/docling_layout.py) | `callout_box` classifies a region; it does not identify title/content members of a structural callout. |
| Plain JSON dict/list results | [Result building](../src/acessilia_toolbox/core/result_builder.py) forwards these directly, bypassing manifest normalization and its metadata allowlist. This forwarding is not group validation. |

The [builder allowlist](../src/acessilia_toolbox/core/normalization/builder.py)
does not import `callout_*` fields from arbitrary provider metadata. None of the
attribute-style adapters above currently defines such an ingress contract.
Synthetic existing-group tests prove protection inside grouping, not preservation
from a provider's wire response.

Future support needs a real, versioned provider response fixture identifying
authoritative group IDs, roles and members. Its adapter must map and validate
those references and page boundaries before grouping. A `callout_box` label
alone is insufficient. [#192](https://github.com/A11yDevs/acessilia-toolbox/issues/192)
tracks that prerequisite and the provider-specific contract; the generic
metadata allowlist is unchanged.

## Published dependency

The complete API from [docstruct PR #983](https://github.com/A11yDevs/acessilia/pull/983)
is published in [docstruct 0.6.0](https://github.com/A11yDevs/acessilia/releases/tag/docstruct-v0.6.0).
`pyproject.toml` pins its official wheel URL and SHA-256, and `uv.lock` records
the same artifact. The downloaded wheel was checked against the release's
`SHA256SUMS` before updating the pin. Installation and CI use the published
artifact directly; no companion source checkout or `PYTHONPATH` override is needed.
Future updates follow [the dependency workflow](dev-workflow.md#6-updating-docstruct).
