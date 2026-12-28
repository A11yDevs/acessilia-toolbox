# DOCX and PDF/UA from a canonical document, version 2

```text
document.export.docx@2   : canonical document -> Word document, receipt
document.export.pdf_ua@2 : canonical document -> tagged PDF/UA-1, receipt
```

Version 1 of both capabilities renders a Pandoc AST that the caller built. Version 2
takes the canonical document, runs the same gate as the
[TXT and HTML export](canonical-export.md), builds the AST here and renders it once. For
PDF/UA the caller can also authorize a bounded recovery of the formulas LaTeX refuses.
The providers (`pandoc-docx`, `pandoc-pdf-ua`), their sidecar and their configuration
are the same as in version 1.

## Version 1 and calls without a version

**Version 1 stays published throughout 0.3.0.** It may be withdrawn only in a later
release, after the Core uses version 2.

A call that names no version gets the highest one, so it now reaches version 2, which
refuses an AST with `invalid_input` and reason `pandoc_ast_not_accepted`, before anything
is rendered. To keep sending an AST, name the version: `version=1` in the REST form or
`--capability-version 1` in the CLI. An MCP tool always runs the highest version, so an
AST can no longer be rendered through MCP. The Acessilia SDK always names the version.

## Request

[`canonical-export-request@2`](../schemas/canonical-export-request@2.json), as
`application/json`, with no execution parameters:

``` json
{
  "contract": "canonical-export@2",
  "representation": "docstruct-canonical-mapping",
  "source": {"document_id": "doc-1", "revision": "r1", "digest": "sha256:…"},
  "document": {"id": "doc-1", "language": "pt-BR", "…": "…"},
  "format": "pdf_ua",
  "authorization": {
    "profile": "pdf_ua",
    "options": {"lang": "pt-BR"},
    "recovery": {"policy": "degrade_math", "max_attempts": 8}
  }
}
```

`source`, `document`, `profile` and `lang` follow the rules of
[version 1 of the canonical export](canonical-export.md#representation-ownership-and-compatibility).
`recovery` is `{"policy": "none"}` or, for PDF/UA only, `degrade_math` with 1 to 8
attempts. `options.object_markers` is optional and works as in
[version 1](canonical-export.md#object-markers).

**Send the document without its pictures** (`metadata.src`) and top-level `metadata`:
both formats show only a picture's description. A request may have up to 16 MiB; case 006
has 0.15 MB without pictures.

## Result

[`canonical-export-result@2`](../schemas/canonical-export-result@2.json): the source,
the format, the profile, a reference to the file, a reference to the
[receipt](../schemas/canonical-export-receipt@2.json) and the `recovery` report:

| Field | Meaning |
|---|---|
| `attempts` | Renders after the first one |
| `total_formulas` | Formulas in the document |
| `degraded_formulas` | Positions, from 0 in document order, of the formulas the file shows as text |
| `stopped_by` | `complete`, or the budget that ended the search: `attempts` or `time` |
| `rejection` | Why the first render was refused: `undefined_command`, `render_failed` or `null` |

The receipt also records the digests of the AST before and after formulas became text.
Everything but the rendering is computed again before the result is returned.

## Recovery of refused formulas

Without authorization, a formula that LaTeX refuses fails the export after one render.
With it, the Toolbox searches for the formulas to show as text:

1. When the refusal names the formula the LaTeX log stopped at (a rejection of an
   undefined command), it shows that formula as text and renders again. Each refused
   render names one more refused formula, so the search takes one render per refused
   formula, including the accepted one, when the budget leaves room for a fallback.
2. When the refusal names no formula (other rejections, or a sidecar that does not report
   it), it gets a first accepted file, trying half of the formulas as text, then the
   other half, then all of them, and restores formulas by halves, the largest unresolved
   group first. If formulas without MathML are at most half of the document, they are the
   first half tried. This is the search the Core ran until now, with the same order and
   attempts.

The sidecar reads the formula from markers the Lua filter (`filters/formula_alt.lua`)
writes to the LaTeX log before each formula through the command the template defines
(`pdf_ua.tex`): the last marker before the error names it.

The file delivered is always the last one the renderer accepted, and `degraded_formulas`
describes that file. When a budget ends the search, some of those formulas may be valid.
In the search by named formula, the last render the budget allows shows every formula as
text instead of risking a refused render, so a file is still delivered; `stopped_by` says
which budget ended the search.

Only a refusal of the content (`422` from the sidecar) starts or continues the search. An
unreachable renderer, a timeout, a malformed or oversized AST, or raw TeX ends the export
with no file. A document refused even without formulas fails too.

### Time

A PDF/UA request has 600 s for all its renders. A new one starts only if the provider's
timeout for a single render (180 s) still fits. If the time ends the search, the best
file is delivered with `stopped_by: "time"` and is not cached, since another request may
do better; repeating the same operation id returns the recorded result. If there is no
accepted file yet, the export fails with `provider_timeout`.

The limit is a ceiling. The search by named formula needs room for two renders (360 s):
it degrades the named formula and keeps the last render for the version with every
formula as text; with room for one render only, it goes straight to every formula as
text. The search by halves starts only with room for three renders (540 s), leaving
60 s for the first render. On the deployed renderer, nine renders of a 5-page document
with 16 formulas took 42 s: 2.7 to 3.7 s for each refused one and 7.3 s for each
accepted one. With less than 360 s of room after the first render, a refused document
goes straight to the version with every formula as text.

**A client must wait longer than 600 s**, and so must any proxy on the way. The request
holds one execution slot meanwhile. A cancel takes effect before the next render; the
one already running is not interrupted.

## Errors

| Situation | Code |
|---|---|
| A Pandoc AST, another format, an unknown field or execution parameters | `invalid_input` |
| The document fails the gate | [the codes of the canonical export](canonical-export.md#errors-and-independent-fixtures) |
| The renderer refuses the content (`renderer_refused_content`) or the AST | `invalid_input` |
| A request above 16 MiB or an AST above 20 MiB | `payload_too_large` |
| A file above 100 MiB, or without toolchain versions | `canonical_renderer_invalid` |
| The renderer fails, times out or is unreachable | as in version 1 |

The renderer's own message quotes the document and its working directory, so it is not
repeated: it stays in the sidecar's log.
