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
loads the packaged defaults once per process as an immutable set. The library normalizes whitespace and case.
This is a builder configuration, with no new REST/MCP parameter or contract.

The migration is characterized by 72 inputs recorded from the previous builder
and replay hashes for eleven existing dataset/snapshot fixtures. Five snapshots
are mandatory in the unit suite: missing files fail, and an inventory assertion
checks that snapshot 001 actually groups elements. The six dataset manifests
are optional, run in `tests/snapshot/test_callout_dataset_parity.py`, and report
explicit skips if the dataset is not initialized. Once initialized, missing
dataset files fail too. Keeping optional cases outside the mandatory unit suite
preserves the CI gate that rejects skipped unit tests. Replay removes
old callout annotations before running grouping, so the fixture test exercises
the algorithm without requiring a live extraction provider. The original
fixtures and their provider output remain unchanged.

Callout IDs retain the first member's globally unique builder `reading_order`.
Reordering elements can therefore change group IDs. Existing-group protection
applies to metadata already present on manifest elements; provider metadata
ingress is not generalized by this migration.

## Dependency before merge

This change needs the non-merging grouping API added in the companion
docstruct PR for issue #72. Before merging this Toolbox PR, publish that
docstruct release and update `pyproject.toml` and `uv.lock` with its wheel URL
and SHA-256, following [the dependency workflow](dev-workflow.md#6-updating-docstruct).
Until then, review and test with the companion docstruct source on `PYTHONPATH`;
the currently pinned 0.5.8 release does not provide the new API.
