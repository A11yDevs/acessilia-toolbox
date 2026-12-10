"""Byte-level and structural integrity of the published JSON schemas.

A schema that ships with a byte-order mark, a stray control character, or a
hand-edited key without quotes is not loadable by any consumer. These checks
run over every file in ``schemas/`` because that directory is the public
output contract.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMAS_DIR = PROJECT_ROOT / "schemas"
SCHEMA_FILES = sorted(SCHEMAS_DIR.glob("*.json"))

SCHEMA_ID_PREFIX = "urn:a11y-devs:schema:"


def test_schemas_directory_is_not_empty() -> None:
    assert SCHEMA_FILES, "no schema files found"


@pytest.mark.parametrize("path", SCHEMA_FILES, ids=lambda p: p.name)
def test_schema_parses_as_utf8_json(path: Path) -> None:
    raw = path.read_bytes()

    assert not raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM makes json.loads fail"
    assert b"\r" not in raw, "CRLF line endings leak into the published artifact"

    offending = {
        offset: byte
        for offset, byte in enumerate(raw)
        if byte < 0x20 and byte not in (0x09, 0x0A)
    }
    assert not offending, f"control characters in {path.name}: {offending}"

    json.loads(raw.decode("utf-8"))


@pytest.mark.parametrize("path", SCHEMA_FILES, ids=lambda p: p.name)
def test_schema_declares_a_versioned_identifier(path: Path) -> None:
    schema = json.loads(path.read_text(encoding="utf-8"))

    assert schema.get("$schema"), path.name
    schema_id = schema.get("$id", "")
    assert schema_id.startswith(SCHEMA_ID_PREFIX), path.name
    # The identifier must carry a version so consumers can pin it.
    assert schema_id.rsplit(":", 1)[-1][0].isdigit(), path.name


@pytest.mark.parametrize("path", SCHEMA_FILES, ids=lambda p: p.name)
def test_schema_declares_a_structured_json_type(path: Path) -> None:
    schema = json.loads(path.read_text(encoding="utf-8"))

    assert schema.get("type") in {"object", "array"}, path.name


# The math schemas are shared by capability @1 and @2 (issue #283).
MATH_SCHEMA_STRUCTURES: dict[str, dict[str, object]] = {
    "mathml@1.json": {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "urn:a11y-devs:schema:mathml:1.0.0",
        "type": "object",
        "additionalProperties": False,
        "required": ["mathml"],
        "properties": {
            "mathml": {"type": "string", "minLength": 1},
            "latex": {"type": "string"},
            "direction": {"type": "string", "enum": ["latex-to-mathml", "mathml-to-latex"]},
        },
    },
    "verbalized@1.json": {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "urn:a11y-devs:schema:verbalized:1.0.0",
        "type": "object",
        "additionalProperties": False,
        "required": ["verbalized"],
        "properties": {
            "verbalized": {"type": "string"},
            "latex": {"type": "string"},
            "language": {"type": "string", "pattern": "^[a-z]{2}(-[A-Z]{2})?$"},
        },
    },
}


def _without_annotations(node: object, *, names: bool = False) -> object:
    """Strip schema-level ``title`` and ``description`` annotations recursively.

    Keys directly inside a ``properties`` map are property names rather than
    JSON Schema annotations, so ``names=True`` preserves ``title`` and
    ``description`` there while still stripping annotations inside each
    property's subschema.
    """
    if isinstance(node, list):
        return [_without_annotations(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: _without_annotations(value, names=not names and key == "properties")
        for key, value in node.items()
        if names or key not in {"title", "description"}
    }


def _load_schema(name: str) -> dict[str, object]:
    return dict(json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8")))


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
def test_math_schema_structure_is_unchanged(name: str) -> None:
    schema = _load_schema(name)

    assert _without_annotations(schema) == MATH_SCHEMA_STRUCTURES[name]


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
@pytest.mark.parametrize("field_name", ["description", "title"])
def test_math_schema_structure_rejects_added_annotation_named_property(
    name: str,
    field_name: str,
) -> None:
    mutated = copy.deepcopy(_load_schema(name))
    properties = mutated["properties"]
    assert isinstance(properties, dict)
    properties[field_name] = {"type": "string", "description": "extra annotation-named field"}

    assert _without_annotations(mutated) != MATH_SCHEMA_STRUCTURES[name]


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
@pytest.mark.parametrize("field_name", ["description", "title"])
def test_math_schema_structure_catches_structural_edits_on_annotation_named_property(
    name: str,
    field_name: str,
) -> None:
    expected = copy.deepcopy(MATH_SCHEMA_STRUCTURES[name])
    expected_props = expected["properties"]
    assert isinstance(expected_props, dict)
    expected_props[field_name] = {"type": "string"}

    baseline = copy.deepcopy(_load_schema(name))
    baseline_props = baseline["properties"]
    assert isinstance(baseline_props, dict)
    baseline_props[field_name] = {
        "type": "string",
        "title": "Field title",
        "description": "Field description",
    }
    assert _without_annotations(baseline) == expected

    retyped = copy.deepcopy(baseline)
    retyped_props = retyped["properties"]
    assert isinstance(retyped_props, dict)
    retyped_props[field_name]["type"] = "integer"
    assert _without_annotations(retyped) != expected

    constrained = copy.deepcopy(baseline)
    constrained_props = constrained["properties"]
    assert isinstance(constrained_props, dict)
    constrained_props[field_name]["minLength"] = 1
    assert _without_annotations(constrained) != expected

    now_required = copy.deepcopy(baseline)
    required = now_required["required"]
    assert isinstance(required, list)
    required.append(field_name)
    assert _without_annotations(now_required) != expected

    removed = copy.deepcopy(baseline)
    removed_props = removed["properties"]
    assert isinstance(removed_props, dict)
    del removed_props[field_name]
    assert _without_annotations(removed) != expected


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
def test_math_schema_structure_ignores_annotation_only_changes(name: str) -> None:
    reannotated = copy.deepcopy(_load_schema(name))
    reannotated["title"] = "Updated root title"
    reannotated["description"] = "Updated root description."
    properties = reannotated["properties"]
    assert isinstance(properties, dict)
    properties["latex"]["title"] = "Added latex title"
    properties["latex"]["description"] = "Updated latex description."

    assert _without_annotations(reannotated) == MATH_SCHEMA_STRUCTURES[name]

    for field_name in ("description", "title"):
        expected = copy.deepcopy(MATH_SCHEMA_STRUCTURES[name])
        expected_props = expected["properties"]
        assert isinstance(expected_props, dict)
        expected_props[field_name] = {"type": "string"}

        with_field = copy.deepcopy(reannotated)
        with_field_props = with_field["properties"]
        assert isinstance(with_field_props, dict)
        with_field_props[field_name] = {
            "type": "string",
            "title": "Changed annotation title",
            "description": "Changed annotation description.",
        }
        assert _without_annotations(with_field) == expected


_LATEX_FORMULA = "normalize_named_operators(bare_latex(expression))"
_V1_MARKER_RE = re.compile(r"@1(?!\d)")
_V2_MARKER_RE = re.compile(r"@2(?!\d)")


def is_version_neutral_latex_description(name: str, description: str) -> bool:
    """Return whether a schema's ``latex`` description covers @1 and @2 neutrally.

    Requires only stable tokens (``@1``, ``@2``, the canonical @2 formula,
    ``manifest``, and case-insensitive ``from LaTeX`` exclusively for
    ``mathml@1.json``) so accurate rewordings pass while regressions to the
    pre-#293 unconditional-original wording fail.

    Accepted limitation: token checks cannot prove which semantics belong to
    @1 versus @2 (a description swapping @1 and @2 would still pass); pairing
    each capability version to its behaviour remains a review responsibility.
    """
    if name not in MATH_SCHEMA_STRUCTURES:
        raise ValueError(f"Unknown math schema: {name}")
    lowered = description.lower()
    has_stable_markers = (
        bool(_V1_MARKER_RE.search(description))
        and bool(_V2_MARKER_RE.search(description))
        and _LATEX_FORMULA in description
        and "manifest" in lowered
    )
    has_latex_origin_qualifier = "from latex" in lowered
    return has_stable_markers and has_latex_origin_qualifier == (name == "mathml@1.json")


def _load_latex_description(name: str) -> str:
    schema = _load_schema(name)
    properties = schema["properties"]
    assert isinstance(properties, dict)
    latex = properties["latex"]
    assert isinstance(latex, dict)
    return str(latex["description"])


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
def test_math_schema_latex_description_covers_both_capability_versions(name: str) -> None:
    assert is_version_neutral_latex_description(name, _load_latex_description(name))


_REWORDED_LATEX_DESCRIPTIONS: dict[str, str] = {
    "mathml@1.json": (
        "Per the capability Manifest, when converting from latex, @2 emits "
        "normalize_named_operators(bare_latex(expression)) while @1 preserves the "
        "original LaTeX input."
    ),
    "verbalized@1.json": (
        "Defined by the capability Manifest: @2 carries "
        "normalize_named_operators(bare_latex(expression)), whereas @1 keeps the "
        "original LaTeX input unchanged."
    ),
}


def _without_marker(description: str, marker: str) -> str:
    # Match case-insensitively when the guard does so (``manifest``) so a
    # capitalized rewording does not leave a stale marker after removal.
    flags = re.IGNORECASE if marker == "manifest" else 0
    return re.sub(re.escape(marker), "", description, flags=flags)


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
def test_latex_description_guard_accepts_reworded_paraphrases(name: str) -> None:
    assert is_version_neutral_latex_description(name, _REWORDED_LATEX_DESCRIPTIONS[name])


@pytest.mark.parametrize(
    ("name", "description"),
    [
        ("mathml@1.json", "Original LaTeX source, when converted from LaTeX."),
        ("verbalized@1.json", "Original LaTeX source expression."),
    ],
)
def test_latex_description_guard_rejects_pre_293_wording(
    name: str,
    description: str,
) -> None:
    assert not is_version_neutral_latex_description(name, description)


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
@pytest.mark.parametrize("marker", ["@1", "@2", _LATEX_FORMULA, "manifest"])
def test_latex_description_guard_rejects_missing_marker(name: str, marker: str) -> None:
    mutated = _without_marker(_load_latex_description(name), marker)

    assert not is_version_neutral_latex_description(name, mutated)


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
@pytest.mark.parametrize("manifest_word", ["Manifest", "MANIFEST"])
def test_latex_description_guard_handles_capitalized_manifest(
    name: str,
    manifest_word: str,
) -> None:
    reworded = _REWORDED_LATEX_DESCRIPTIONS[name].replace("Manifest", manifest_word)
    assert is_version_neutral_latex_description(name, reworded)

    mutated = _without_marker(reworded, "manifest")
    assert not is_version_neutral_latex_description(name, mutated)


@pytest.mark.parametrize("name", MATH_SCHEMA_STRUCTURES)
def test_latex_description_guard_rejects_swapped_qualifier(name: str) -> None:
    other = "verbalized@1.json" if name == "mathml@1.json" else "mathml@1.json"

    assert not is_version_neutral_latex_description(name, _load_latex_description(other))
