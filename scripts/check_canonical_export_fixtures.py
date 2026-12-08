"""Check published issue-256 fixtures with stdlib/jsonschema only.

Run from any directory with a generic Python/jsonschema environment. No Toolbox,
Docstruct, SDK, Core, service, provider or credentials are required.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "tests/fixtures/canonical_export/v1"


def read(path: Path) -> object:
    return json.loads(path.read_bytes())


def fingerprint(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def main() -> None:
    manifest = json.loads((BASE / "manifest.json").read_bytes())
    request_schema = read(ROOT / "schemas/canonical-export-request@1.json")
    receipt_schema = read(ROOT / "schemas/canonical-export-receipt@1.json")
    canonical_schema = read(ROOT / "contract/canonical-export@1/docstruct-schema.json")
    for name, expected in manifest["files"].items():
        assert hashlib.sha256((BASE / name).read_bytes()).hexdigest() == expected, name
    source = json.loads((BASE / "positive/request.json").read_bytes())
    receipt_bytes = (BASE / "positive/receipt.json").read_bytes()
    receipt = json.loads(receipt_bytes)
    normalized = read(BASE / "positive/normalized.json")
    artifact = (BASE / "positive/artifact.txt").read_bytes()
    jsonschema.validate(source, request_schema)
    jsonschema.validate(receipt, receipt_schema)
    jsonschema.validate(normalized, canonical_schema)
    assert source["source"]["digest"] == fingerprint(source["document"])
    assert receipt["source"] == source["source"]
    assert receipt["normalized_document"] == normalized
    assert receipt["normalized_digest"] == fingerprint(normalized)
    assert receipt["schema"]["digest"] == fingerprint(canonical_schema)
    assert receipt["authorization"] == source["authorization"]
    assert manifest["evidence_digest"] == "sha256:" + hashlib.sha256(receipt_bytes).hexdigest()
    assert receipt["artifact"]["artifact_id"] == manifest["artifact_digest"]
    assert manifest["artifact_digest"] == "sha256:" + hashlib.sha256(artifact).hexdigest()
    assert receipt["artifact"]["size_bytes"] == len(artifact)

    varied_source = json.loads((BASE / "positive/varied-request.json").read_bytes())
    varied_receipt_bytes = (BASE / "positive/varied-receipt.json").read_bytes()
    varied_receipt = json.loads(varied_receipt_bytes)
    varied_normalized = read(BASE / "positive/varied-normalized.json")
    varied_artifact = (BASE / "positive/varied-artifact.txt").read_bytes()
    jsonschema.validate(varied_source, request_schema)
    jsonschema.validate(varied_receipt, receipt_schema)
    jsonschema.validate(varied_normalized, canonical_schema)
    assert varied_source["source"]["digest"] == fingerprint(varied_source["document"])
    assert varied_receipt["source"] == varied_source["source"]
    assert varied_receipt["normalized_document"] == varied_normalized
    assert varied_receipt["normalized_digest"] == fingerprint(varied_normalized)
    assert varied_receipt["schema"]["digest"] == fingerprint(canonical_schema)
    assert varied_receipt["authorization"] == varied_source["authorization"]
    assert manifest["varied_evidence_digest"] == "sha256:" + hashlib.sha256(
        varied_receipt_bytes
    ).hexdigest()
    assert varied_receipt["artifact"]["artifact_id"] == manifest["varied_artifact_digest"]
    assert manifest["varied_artifact_digest"] == "sha256:" + hashlib.sha256(
        varied_artifact
    ).hexdigest()
    assert varied_receipt["artifact"]["size_bytes"] == len(varied_artifact)

    for path in sorted((BASE / "negative").glob("*.json")):
        case = json.loads(path.read_bytes())
        jsonschema.validate(case["request"], request_schema)
        assert case["request"]["source"]["digest"] == fingerprint(case["request"]["document"])
        if case["error"]["code"] == "canonical_schema_invalid":
            try:
                jsonschema.validate(case["request"]["document"], canonical_schema)
            except jsonschema.ValidationError:
                pass
            else:
                raise AssertionError(f"Expected schema refusal: {path.name}")
    for path in sorted((BASE / "substitution").glob("*.json")):
        case = json.loads(path.read_bytes())
        jsonschema.validate(case["request"], request_schema)
        jsonschema.validate(case["receipt"], receipt_schema)
        assert (
            fingerprint(case["receipt"]) != case["expected_evidence_digest"]
            or case["request"]["source"] != case["receipt"]["source"]
            or case["request"]["authorization"] != case["receipt"]["authorization"]
        ), path.name
    print("Canonical export fixtures: schemas, hashes and linkage passed (no ecosystem runtime).")


if __name__ == "__main__":
    main()
