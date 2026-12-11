"""What the cache layer records in a stored result document on a hit.

A cache hit never reaches the provider, so a member of the published result that
only the cache can answer truthfully would otherwise be replayed with the value
the provider wrote for the execution that produced the entry. ``math.recognize@2``
publishes exactly two such members: ``provenance.cache_hit`` and
``provenance.recognition_mode``. The provider asserts ``remote_ocr`` for a
recognition it ran; a served entry is ``cache_only``
(A11yDevs/acessilia#1131 §3.3, risk R10).

The knowledge stays with the adapter that serves the pair: it declares
``cache_hit_document_fields``, a ``{(capability id, version): members}`` map read
defensively like ``pre_cache_input_ceiling``, so no capability is special-cased
in the executor and an adapter serving several versions only changes the ones
that publish such a member. The declaration names members, never creates them: a
document that does not carry the declared path means the adapter and the
published schema disagree, which is a configuration error rather than a silently
misstated result.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from acessilia_toolbox.core.capability import CapabilityManifest
from acessilia_toolbox.core.errors import ConfigurationError
from acessilia_toolbox.core.result_builder import CapabilityResult

#: Declaration attribute on the adapter, keyed by ``(capability id, version)``.
DECLARATION = "cache_hit_document_fields"


def declared(
    adapter: object, manifest: CapabilityManifest
) -> Mapping[str, Any] | None:
    """The members this adapter records on a hit for the served pair, if any."""
    fields = getattr(adapter, DECLARATION, None)
    if not isinstance(fields, Mapping):
        return None
    declared_fields = fields.get((manifest.id, manifest.version))
    if isinstance(declared_fields, Mapping):
        return declared_fields
    return None


def apply(
    adapter: object, manifest: CapabilityManifest, result: CapabilityResult
) -> CapabilityResult:
    """Record the cache-observed members in the document a hit serves."""
    fields = declared(adapter, manifest)
    if not fields:
        return result
    document = result.document
    if not isinstance(document, dict):
        raise _disagreement(manifest, "the result document is not an object")
    _write(document, fields, manifest, path="")
    return result


def _write(
    target: dict[str, Any], members: Mapping[str, Any], manifest: CapabilityManifest, *, path: str
) -> None:
    for name, value in members.items():
        member_path = f"{path}{name}"
        if isinstance(value, Mapping):
            nested = target.get(name)
            if not isinstance(nested, dict):
                raise _disagreement(manifest, f"the document has no {member_path} object")
            _write(nested, value, manifest, path=f"{member_path}.")
            continue
        if name not in target:
            raise _disagreement(manifest, f"the document has no {member_path} member")
        target[name] = value


def _disagreement(manifest: CapabilityManifest, detail: str) -> ConfigurationError:
    """A declaration this code cannot honour fails loudly, never silently."""
    return ConfigurationError(
        f"{manifest.key} publishes cache-observed result members that its "
        f"document does not carry: {detail}",
        capability=manifest.id,
        capability_version=manifest.version,
    )


__all__ = ["DECLARATION", "apply", "declared"]
