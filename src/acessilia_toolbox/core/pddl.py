"""PDDL action fragments derived from capability manifests.

The toolbox publishes fragments; the agentic core composes them into a domain
and generates problems. The planner is never invoked here.

The dialect is propositional: every predicate has arity zero and every action
has ``:parameters ()``, with no ``:types``. A predicate says that something
holds in the one world the planner reasons about; it does not bind a document,
an artifact or any other object, so the domain cannot tell two documents apart.

``semantics.requires`` are the action's preconditions and
``semantics.produces`` its positive effects, exactly as declared. An explicit
``requires: []`` is an action without preconditions. A manifest that omits
``semantics``, or declares no effect, has no planning meaning: rendering it
raises :class:`PlanningNotRepresentableError` instead of inventing predicates.
``execution.deterministic`` is not read: a non-deterministic capability is
rendered with the effects it declares, which say what it may produce, not that
a run produced them.
"""

from __future__ import annotations

from collections.abc import Sequence

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.errors import ToolboxError

#: Why a manifest cannot be rendered.
SEMANTICS_MISSING = "semantics_missing"
NO_EFFECTS = "no_effects"


class PlanningNotRepresentableError(ToolboxError):
    """Some capabilities have no planning meaning in the propositional dialect."""

    code = "planning_not_representable"
    http_status = 422

    def __init__(self, problems: Sequence[tuple[str, str]]) -> None:
        listed = ", ".join(f"{key} ({reason})" for key, reason in problems)
        super().__init__(
            f"capabilities without a PDDL representation: {listed}",
            capabilities=[{"capability": key, "reason": reason} for key, reason in problems],
        )


def planning_problem(manifest: CapabilityManifest) -> str | None:
    """Why ``manifest`` cannot be rendered as an action, or ``None`` if it can.

    ``semantics`` counts as declared when the manifest sets the field, even to
    ``requires: []``; only an omitted field is missing.
    """
    if "semantics" not in manifest.model_fields_set:
        return SEMANTICS_MISSING
    if not manifest.semantics.produces:
        return NO_EFFECTS
    return None


def _require_representable(manifests: Sequence[CapabilityManifest]) -> None:
    problems = [
        (manifest.key, reason)
        for manifest in manifests
        if (reason := planning_problem(manifest)) is not None
    ]
    if problems:
        raise PlanningNotRepresentableError(problems)


def capability_action(manifest: CapabilityManifest) -> str:
    """Render a single PDDL action from a capability manifest.

    The action name is derived from the capability ID, replacing dots with
    hyphens so it stays valid PDDL syntax; a comment before it names the
    capability and version it came from.
    """
    _require_representable([manifest])
    lines = [
        f"  ; capability {manifest.key}",
        f"  (:action {_action_name(manifest.id)}",
        "    :parameters ()",
    ]
    if manifest.semantics.requires:
        lines.append(f"    :precondition (and {_atoms(manifest.semantics.requires)})")
    lines.append(f"    :effect (and {_atoms(manifest.semantics.produces)}))")
    return "\n".join(lines)


def domain_fragment(manifests: Sequence[CapabilityManifest]) -> str:
    """Build a domain fragment from a list of capability manifests.

    The fragment is self-contained: predicates and actions derived solely from
    the manifests, every predicate used being declared. It is all or nothing:
    one manifest that cannot be rendered fails the whole fragment, so a
    partial domain is never published.

    Action names carry no version, so ``manifests`` must hold one version per
    capability ID, as ``registry.latest()`` does; two versions of the same ID
    raise ``ValueError`` instead of rendering two actions with one name.
    """
    ids = [manifest.id for manifest in manifests]
    repeated = sorted({capability_id for capability_id in ids if ids.count(capability_id) > 1})
    if repeated:
        raise ValueError(f"one version per capability is required, got several of {repeated}")
    _require_representable(manifests)
    predicates: set[str] = set()
    for manifest in manifests:
        predicates.update(manifest.semantics.requires)
        predicates.update(manifest.semantics.produces)

    lines = ["(define (domain acessilia-toolbox-fragment)", "  (:requirements :strips)"]
    if predicates:
        lines.append("  (:predicates")
        lines.extend(f"    ({predicate})" for predicate in sorted(predicates))
        lines[-1] += ")"
    lines.extend(capability_action(manifest) for manifest in manifests)
    lines.append(")")
    return "\n".join(lines)


def predicates_list(capabilities: CapabilityRegistry) -> list[str]:
    """All predicates across every registered version of every capability.

    Fails like :func:`domain_fragment` when a registered manifest has no
    planning meaning, so no predicate is listed for a capability that the
    domain would refuse.
    """
    manifests = capabilities.manifests()
    _require_representable(manifests)
    predicates: set[str] = set()
    for manifest in manifests:
        predicates.update(manifest.semantics.requires)
        predicates.update(manifest.semantics.produces)
    return sorted(predicates)


def _atoms(predicates: Sequence[str]) -> str:
    return " ".join(f"({predicate})" for predicate in predicates)


def _action_name(capability_id: str) -> str:
    return capability_id.replace(".", "-")
