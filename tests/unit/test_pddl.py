"""PDDL domain fragment generation from capability manifests.

The dialect is propositional (arity-zero predicates, ``:parameters ()``, no
``:types``). Fragments are parsed with a real PDDL parser, not only searched
for substrings.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pddl import parse_domain, parse_problem
from pddl.logic.base import And
from pddl.logic.predicates import Predicate

from acessilia_toolbox.core.capability import CapabilityManifest, CapabilityRegistry
from acessilia_toolbox.core.pddl import (
    NO_EFFECTS,
    SEMANTICS_MISSING,
    PlanningNotRepresentableError,
    capability_action,
    domain_fragment,
    planning_problem,
    predicates_list,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAPABILITIES_DIR = PROJECT_ROOT / "capabilities"

MINIMAL = {
    "id": "document.ocr",
    "version": 1,
    "description": "Extract text from scanned documents.",
    "input": {"schema": "artifact/document@1"},
    "output": {"schema": "artifact/document-text@1"},
    "semantics": {"requires": ["scanned", "image_readable"], "produces": ["text_available"]},
}
WITHOUT_SEMANTICS = {k: v for k, v in MINIMAL.items() if k != "semantics"}
NO_PRECONDITION = {
    **MINIMAL,
    "id": "dataset.enumerate",
    "semantics": {"requires": [], "produces": ["datasets_available"]},
}


def _manifest(data: dict) -> CapabilityManifest:
    return CapabilityManifest.model_validate(data)


def _shipped() -> CapabilityRegistry:
    return CapabilityRegistry.from_directory(CAPABILITIES_DIR)


def _parse(tmp_path: Path, domain: str, problem: str | None = None):
    domain_file = tmp_path / "domain.pddl"
    domain_file.write_text(domain)
    parsed = parse_domain(domain_file)
    if problem is None:
        return parsed, None
    problem_file = tmp_path / "problem.pddl"
    problem_file.write_text(problem)
    return parsed, parse_problem(problem_file)


def _atoms(formula) -> set[str]:
    if formula is None:
        return set()
    if isinstance(formula, And):
        return {atom for operand in formula.operands for atom in _atoms(operand)}
    assert isinstance(formula, Predicate), f"not a positive atom: {formula!r}"
    assert formula.arity == 0, f"{formula.name} has arguments"
    return {formula.name}


def _problem(init: set[str], goal: set[str]) -> str:
    return f"""(define (problem probe)
  (:domain acessilia-toolbox-fragment)
  (:init {" ".join(f"({p})" for p in sorted(init))})
  (:goal (and {" ".join(f"({p})" for p in sorted(goal))})))"""


def _assert_structure(text: str) -> None:
    """Propositional dialect: no variables, types or separators between them."""
    assert "?" not in text, "a variable is left in the fragment"
    assert ":types" not in text
    assert "," not in text
    for parameters in re.findall(r":parameters \(([^)]*)\)", text):
        assert parameters == ""


# --- rendering ------------------------------------------------------------


def test_action_name_replaces_dots_with_hyphens() -> None:
    action = capability_action(_manifest(MINIMAL))

    assert "(:action document-ocr\n" in action
    assert "; capability document.ocr@1" in action


def test_action_includes_preconditions_and_effects() -> None:
    action = capability_action(_manifest(MINIMAL))

    assert ":precondition (and (scanned) (image_readable))" in action
    assert ":effect (and (text_available))" in action
    _assert_structure(action)


def test_semantics_absent_is_refused_without_defaults() -> None:
    manifest = _manifest(WITHOUT_SEMANTICS)

    assert planning_problem(manifest) == SEMANTICS_MISSING
    with pytest.raises(PlanningNotRepresentableError) as raised:
        capability_action(manifest)
    assert raised.value.code == "planning_not_representable"
    assert raised.value.http_status == 422
    assert raised.value.details == {
        "capabilities": [{"capability": "document.ocr@1", "reason": SEMANTICS_MISSING}]
    }
    assert "document-available" not in raised.value.message


def test_explicit_empty_requires_is_an_action_without_precondition() -> None:
    """``requires: []`` is declared semantics, unlike an omitted field."""
    manifest = _manifest(NO_PRECONDITION)
    absent = _manifest(WITHOUT_SEMANTICS)

    # Both have an empty ``requires`` list once parsed; only the field set tells them apart.
    assert manifest.semantics.requires == absent.semantics.requires == []
    assert planning_problem(manifest) is None
    action = capability_action(manifest)
    assert ":precondition" not in action
    assert ":effect (and (datasets_available))" in action
    assert "document-available" not in action
    _assert_structure(action)


def test_declared_semantics_without_effect_is_refused() -> None:
    manifest = _manifest({**MINIMAL, "semantics": {"requires": ["scanned"], "produces": []}})

    assert planning_problem(manifest) == NO_EFFECTS
    with pytest.raises(PlanningNotRepresentableError):
        capability_action(manifest)


def test_non_determinism_does_not_change_the_action() -> None:
    deterministic = capability_action(_manifest(MINIMAL))
    variable = capability_action(_manifest({**MINIMAL, "execution": {"deterministic": False}}))

    assert variable == deterministic


# --- domain ---------------------------------------------------------------


def test_domain_fragment_parses_and_declares_every_predicate(tmp_path: Path) -> None:
    manifests = [
        _manifest(MINIMAL),
        _manifest(
            {
                **MINIMAL,
                "id": "table.extract",
                "semantics": {"requires": ["structured"], "produces": ["tables_available"]},
            }
        ),
        _manifest(NO_PRECONDITION),
    ]
    fragment = domain_fragment(manifests)
    domain, _ = _parse(tmp_path, fragment)

    assert fragment.startswith("(define (domain acessilia-toolbox-fragment)")
    assert [str(r) for r in domain.requirements] == [":strips"]
    declared = {p.name for p in domain.predicates}
    assert declared == {
        "scanned", "image_readable", "text_available",
        "structured", "tables_available", "datasets_available",
    }
    assert all(p.arity == 0 for p in domain.predicates)
    used = set()
    for action in domain.actions:
        assert action.parameters == ()
        used |= _atoms(action.precondition) | _atoms(action.effect)
    assert used == declared
    _assert_structure(fragment)


def test_one_unrepresentable_manifest_fails_the_whole_domain() -> None:
    with pytest.raises(PlanningNotRepresentableError) as raised:
        domain_fragment([_manifest(MINIMAL), _manifest({**WITHOUT_SEMANTICS, "id": "chem.render"})])

    assert raised.value.details["capabilities"] == [
        {"capability": "chem.render@1", "reason": SEMANTICS_MISSING}
    ]


def test_domain_fragment_refuses_two_versions_of_one_capability() -> None:
    """Action names carry no version; the routes pass ``latest()``."""
    versions = [_manifest(MINIMAL), _manifest({**MINIMAL, "version": 2})]

    with pytest.raises(ValueError, match=r"document\.ocr"):
        domain_fragment(versions)
    latest = domain_fragment(CapabilityRegistry(versions).latest())
    assert latest.count("(:action document-ocr\n") == 1


def test_empty_registry_is_an_empty_domain(tmp_path: Path) -> None:
    registry = CapabilityRegistry()
    fragment = domain_fragment(registry.latest())
    domain, _ = _parse(tmp_path, fragment)

    assert domain.actions == set()
    assert domain.predicates == set()
    assert predicates_list(registry) == []
    assert "document-available" not in fragment


def test_predicates_list_covers_every_version_and_fails_like_the_domain() -> None:
    """The domain renders ``latest()``; the predicate list reads ``manifests()``."""
    current = _manifest({**MINIMAL, "version": 2})
    older = _manifest({**WITHOUT_SEMANTICS, "version": 1})
    registry = CapabilityRegistry([older, current])

    assert registry.latest() == [current]
    assert domain_fragment(registry.latest())
    with pytest.raises(PlanningNotRepresentableError) as raised:
        predicates_list(registry)
    assert raised.value.details["capabilities"] == [
        {"capability": "document.ocr@1", "reason": SEMANTICS_MISSING}
    ]

    registry = CapabilityRegistry([_manifest(MINIMAL), _manifest(NO_PRECONDITION)])
    predicates = predicates_list(registry)
    assert predicates == sorted(predicates)
    assert predicates == ["datasets_available", "image_readable", "scanned", "text_available"]


# --- shipped manifests ----------------------------------------------------


def test_shipped_domain_parses_with_a_real_parser(tmp_path: Path) -> None:
    registry = _shipped()
    fragment = domain_fragment(registry.latest())
    domain, _ = _parse(tmp_path, fragment)

    assert {a.name for a in domain.actions} == {
        m.id.replace(".", "-") for m in registry.latest()
    }
    used = set()
    for action in domain.actions:
        assert action.parameters == ()
        used |= _atoms(action.precondition) | _atoms(action.effect)
    assert used == {p.name for p in domain.predicates}
    _assert_structure(fragment)


def test_every_shipped_version_renders_a_parsable_action(tmp_path: Path) -> None:
    for manifest in _shipped().manifests():
        fragment = domain_fragment([manifest])
        domain, _ = _parse(tmp_path, fragment)
        assert len(domain.actions) == 1, manifest.key


def test_shipped_dataset_list_stays_plannable_without_precondition(tmp_path: Path) -> None:
    manifest = _shipped().get("dataset.list", 1)
    assert manifest.semantics.requires == []

    domain, problem = _parse(
        tmp_path, domain_fragment([manifest]), _problem(set(), {"datasets_available"})
    )
    [action] = domain.actions
    assert action.precondition is None
    assert _atoms(action.effect) == {"datasets_available"}
    assert {p.name for p in problem.init} == set()


def test_two_requirements_give_an_applicable_operator(tmp_path: Path) -> None:
    manifest = _shipped().get("document.adjudicate.page", 1)
    requires = set(manifest.semantics.requires)
    produces = set(manifest.semantics.produces)
    assert len(requires) == 2

    domain, problem = _parse(tmp_path, domain_fragment([manifest]), _problem(requires, produces))
    [action] = domain.actions
    precondition = _atoms(action.precondition)
    init = {atom.name for atom in problem.init}

    assert precondition == requires
    assert precondition <= init, "the operator is not applicable in the fixture problem"
    assert _atoms(action.effect) >= _atoms(problem.goal)
    for missing in requires:
        assert not precondition <= init - {missing}


def test_shipped_non_deterministic_capabilities_keep_their_declared_effects() -> None:
    for manifest in _shipped().latest():
        if manifest.execution.deterministic:
            continue
        action = capability_action(manifest)
        assert f":effect (and {' '.join(f'({p})' for p in manifest.semantics.produces)})" in action
