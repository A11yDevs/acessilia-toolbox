# PDF/UA validation

``` text
pdf.validate.pdf_ua : PDF -> PDF/UA-1 (or PDF/UA-2) validation report
```

The `verapdf` provider calls the `verapdf-validate` sidecar
(`docker/verapdf-validate.Dockerfile`), which runs a pinned veraPDF CLI on a JRE
and reduces its report to `artifact/pdf-validation-report@1` (`@2` on
request). Configure the endpoint with `VERAPDF_VALIDATE_URL`.

It complements [PDF/UA export](pdf-ua-export.md): `document.export.pdf_ua`
produces a tagged PDF, this capability checks it. Any PDF can be validated,
whatever produced it.

Two versions of the contract are published side by side.

| | Version 1 | Version 2 (latest) |
|---|---|---|
| Result | `artifact/pdf-validation-report@1`: the standard profile's verdict | `artifact/pdf-validation-report@2`: every version 1 field, unchanged, plus `supplement` |
| Selection | explicit `version=1` only | default when no version is given |

Version 1 stays executable through REST (`version=1`) and the CLI
(`--capability-version 1`) while clients migrate, and is not changed by
version 2. MCP tools, which take no version, expose only version 2. The
catalogue flags version 2 with `latest: true` (see
[api.md](api.md#capability-versions)).

## Version 2: the Acessilia PDF/UA-1 supplement

On the `ua1` profile, version 2 additionally runs a second, Acessilia-authored
veraPDF profile next to the standard one
(`docker/verapdf-validate/profiles/acessilia-ua1-supplement.xml`,
A11yDevs/acessilia-toolbox#124): Matterhorn Protocol 1.1 checks the published
PDF/UA-1 profile does not run. `ListNumbering` is the first one: the PDF/UA-1
profile has no rule for it, so a list tagged with a PDF 2.0 value such as
`Ordered` or `Unordered` passes PDF/UA-1 even though ISO 32000-1, 14.8.5.5 (the
PDF 1.7 base PDF/UA-1 builds on) does not define that value.

`compliant` stays the standard profile's own verdict in both versions, never
affected by the supplement; its result is reported next to it, in its own
`supplement` object:

``` json
"supplement": {
  "name": "Acessilia PDF/UA-1 supplement",
  "hash": "sha256:…",
  "applicable": true,
  "ran": true,
  "error": null,
  "summary": {"passed_rules": 0, "failed_rules": 1, "passed_checks": 0, "failed_checks": 1},
  "failures": [
    {
      "specification": "ISO_14289_1",
      "clause": "7.6",
      "test_number": 101,
      "description": "The ListNumbering attribute of an L structure element shall have a PDF 1.7 value …",
      "object": "SEL",
      "test": "ListNumbering == null || […]",
      "tags": ["structure", "list"],
      "failed_checks": 1,
      "checks": [{"context": "root/document[0]/L[0]", "message": "ListNumbering Ordered is not a PDF 1.7 value"}]
    }
  ]
}
```

On the `ua2` profile the supplement does not apply, and the report says so
explicitly instead of omitting the section: `applicable` is `false`, `ran` is
`false`, `error` is `null`, `summary` is `null` and `failures` is empty. A
supplement that could not run on `ua1` (for example it ran out of its share of
the shared validation budget, see Caching below) is reported the same way
except `applicable` stays `true` and `error` names why — `ran: false` must
never be read as "no failures" in either case. If the supplement profile
itself cannot be read (for example a wrong `VERAPDF_UA1_SUPPLEMENT_PATH`), the
standard verdict is still returned: `ua1` reports `applicable: true`,
`ran: false` with the reason in `error`, and `ua2` stays not applicable.

A `verapdf-validate` sidecar from before #124 never reports `supplement` at
all: version 1 against it is unaffected, version 2 fails explicitly instead of
silently serving an incomplete contract.

## Request

``` bash
curl -H "Authorization: Bearer $TOOLBOX_API_KEY" \
  -F file=@document.pdf\;type=application/pdf \
  -F 'parameters={"profile":"ua1"}' \
  http://localhost:8002/v1/capabilities/pdf.validate.pdf_ua:execute
```

| Parameter | Default | Meaning |
|---|---|---|
| `profile` | `ua1` | veraPDF validation profile: `ua1` (ISO 14289-1) or `ua2` (ISO 14289-2) |

A PDF that `document.export.pdf_ua` stored needs no download: send its id in
place of the file, and the Toolbox reads it from the artifact store.

``` bash
curl -H "Authorization: Bearer $TOOLBOX_API_KEY" \
  -F artifact_id=sha256:… \
  http://localhost:8002/v1/capabilities/pdf.validate.pdf_ua:execute
```

## Response

A non-compliant PDF is a **successful** result (`200`): `compliant` is `false`
and `failures` lists each failed rule. Only a file veraPDF cannot read (not a
PDF, damaged, encrypted) is an error: the sidecar answers `422`, which the API
reports as `400`.

``` json
{
  "compliant": false,
  "profile": "ua1",
  "profile_name": "PDF/UA-1 validation profile",
  "statement": "PDF file is not compliant with Validation Profile requirements.",
  "summary": {"passed_rules": 100, "failed_rules": 6, "passed_checks": 29, "failed_checks": 8},
  "failures": [
    {
      "specification": "ISO 14289-1:2014",
      "clause": "7.1",
      "test_number": 11,
      "description": "The logical structure of the conforming file shall be described by a structure hierarchy rooted in the StructTreeRoot entry …",
      "object": "PDDocument",
      "test": "containsStructTreeRoot == true",
      "tags": ["structure"],
      "failed_checks": 1,
      "checks": [{"context": "root/document[0]", "message": "StructTreeRoot entry is not present in the document catalog"}]
    }
  ],
  "validator": {"name": "veraPDF", "version": "1.0.0", "verapdf": "1.30.2"}
}
```

`failed_checks` is the true number of failing objects for a rule; `checks`
lists only the first `VERAPDF_MAX_CHECKS_PER_RULE` (default 5), so a badly
tagged book does not produce a multi-megabyte report. `failures` itself is not
capped, since dropping failed rules would misstate the verdict: at worst it has
one entry per rule of the profile (about 100 for PDF/UA-1, far more for
PDF/UA-2), which keeps a badly broken file's report in the low megabytes. The
report is returned inline and cached as is.

veraPDF checks the machine-verifiable part of PDF/UA. Requirements that need
human judgement (whether alt text is meaningful, whether the reading order
makes sense) are outside any automated validator; see the Matterhorn Protocol
for the split.

## Caching

The cache key covers the PDF bytes, the profile, the sidecar version and the
veraPDF release reported by `/version`. On version 2 it additionally covers
the supplement profile's content hash, also reported by `/version`, so editing
`acessilia-ua1-supplement.xml` invalidates only version 2 cache entries, never
version 1's. Validating the same PDF again returns the stored report;
upgrading veraPDF, or editing the supplement, re-validates.

A version 2 result whose supplement was applicable but did not run (a spent
budget, a timeout, a veraPDF failure, an unreadable profile) is returned to the
caller but not written to the execution cache: the next identical request runs
the sidecar again instead of replaying the failure until the entry expires.
Results whose supplement ran, and `ua2` results where it does not apply, are
cached as before. Version 1 is unaffected: its result carries no supplement, so
it keeps its caching behaviour.

The sidecar's `VERAPDF_TIMEOUT_SECONDS` budget (240 s by default, see Build
below) covers both veraPDF runs on `ua1`: the supplement starts only if time
is left after the standard run, inside what remains of that single budget, so
the two executions never add up to more than the provider's own timeout
(300 s) assumes.

## Build

``` bash
docker build -f docker/verapdf-validate.Dockerfile -t verapdf-validate:latest .
```

The installer is checked against `VERAPDF_SHA256`, and the build validates an
untagged smoke-test PDF through the server's own code, so a broken JRE or
veraPDF install fails the build rather than the first request; the smoke also
exercises the supplement with a minimal tagged `Ordered`/`Decimal` pair of
PDFs (A11yDevs/acessilia-toolbox#124). Upgrade veraPDF by changing
`VERAPDF_VERSION` and `VERAPDF_SHA256` together; upgrade the supplement by
editing `docker/verapdf-validate/profiles/acessilia-ua1-supplement.xml`, whose
content hash changes the version 2 cache key on its own.

| Variable | Default | Meaning |
|---|---|---|
| `VERAPDF_TIMEOUT_SECONDS` | `240` | Per-file validation limit, shared by the standard and supplement runs on `ua1`; the sidecar answers `504` past it |
| `VERAPDF_MAX_PDF_BYTES` | 200 MiB | Largest accepted PDF |
| `VERAPDF_MAX_CHECKS_PER_RULE` | `5` | Failing contexts listed per rule |
| `VERAPDF_UA1_SUPPLEMENT_PATH` | `profiles/acessilia-ua1-supplement.xml` | Supplement profile XML; overridable for local testing |
| `JAVA_OPTS` | `-Xmx1g` | JVM options; raise the heap for very large PDFs |

## Tests

`tests/unit/test_pdf_ua_validation.py` covers the adapter, the executor and the
report normalization against real veraPDF 1.30.2 reports in
`tests/fixtures/verapdf/`, including the supplement section
(`supplement-ordered.json`, `supplement-decimal.json`) and version 2's
explicit failure against a sidecar too old to report it.
`tests/integration/test_verapdf_toolchain.py` runs the real CLI (set
`VERAPDF_BIN` when it is not on PATH), including the supplement against a
minimal tagged `Ordered`/`Decimal` pair, and, when pandoc and lualatex are
installed, checks that a PDF rendered by `pdf-ua-render` passes PDF/UA-1.
