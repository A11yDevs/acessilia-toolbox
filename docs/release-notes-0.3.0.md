# 0.3.0 compatibility notes (unreleased)

Changes that a client of the Toolbox can see, collected for the 0.3.0 release.
0.2.0 is released (tag `v0.2.0`), so its notes are not edited.

## `POST /v1/artifacts` answers with `artifact/reference@1`

The upload route now returns the published reference that `artifact.store`
declares (`schemas/reference@1.json`; ADR-0015 in the Acessilia core,
[#145](https://github.com/A11yDevs/acessilia-toolbox/issues/145)).

| Field | Before | Now |
|---|---|---|
| `artifact_id` | `sha256:<hex>` | unchanged, always canonical |
| `media_type`, `size` | present | unchanged |
| `digest` | absent | **added**: equals `artifact_id` |
| `store` | absent | **added**: `storage_backend`'s value (`s3`, `filesystem`, ...), or `null` without a verified location; never `failover` |
| `storage_backend` | present | **removed** from this route: read `store` |
| `uri` | present | **removed** from this route |
| `filename` | present | **removed** from this route |

Unchanged:

- `GET /v1/artifacts/{artifact_id}/metadata` still returns the stored record,
  with `uri`, `storage_backend` and `filename`.
- The `artifacts` of an execution result keep the stored-record shape.
- The download still names the file in `Content-Disposition`.
- Records written by earlier versions (`.meta.json`, cache entries) are read
  as they are.

Migration: a client that read `uri`, `storage_backend` or `filename` from the
upload response reads them from the metadata route instead, or uses `store`.
The Acessilia SDK's `upload` reads only `artifact_id` and works with both
versions.

## `audio.synthesize@1`: Piper is the primary provider

- `piper-tts` now answers `audio/mpeg` by default. Send `format: "wav"` for the former
  output. The Toolbox and the `piper-tts` sidecar must be updated together: with an older
  sidecar the call fails instead of storing WAV as MP3.
- Piper pauses 0.35 s between sentences, and at the end of each line of a `text/plain`
  document, so titles no longer run into the next line. `PIPER_SENTENCE_SILENCE` or the
  `sentence_silence` parameter changes it; `0` removes the added silence.
- The `piper-tts` sidecar refuses a document whose audio exceeds 4 hours or 256 MiB
  (`PIPER_MAX_AUDIO_SECONDS`, `PIPER_MAX_AUDIO_BYTES`).
- `edge-tts` sends the text of the document to Microsoft and is off by default. A
  deployment serves it with `TOOLBOX_EDGE_TTS_ENABLED=true`; otherwise it is absent from
  `/v1/providers` and a request for it fails with `provider_not_found`.
- The `piper-tts` sidecar is healthy only after its default voice spoke, reports the SHA-256 of
  that voice, no longer uses the `piper-models` volume, which can be removed, and no longer downloads other voices unless `PIPER_DOWNLOAD_VOICES=true`.
- The production Compose declares `piper-tts`. Set `PRODUCTION_PIPER_TTS_IMAGE` to an approved
  digest before the next promotion; the check fails without it
  ([production-deployment.md](production-deployment.md#piper-speech-sidecar)).

See [audio-synthesize.md](audio-synthesize.md).

## The vision model hosted by OpenRouter

New provider `openrouter-qwen3-vl-8b`, off by default because it sends the images and
texts of the document to a third party. A deployment turns it on with
`TOOLBOX_OPENROUTER_VLM_ENABLED=true` and `TOOLBOX_OPENROUTER_API_KEY`. Every request
refuses hosts that keep the data for training. See
[tools.md](tools.md#hosted-model-openrouter).

## `document.export.canonical@1`

New capability, provider `docstruct-export` 1.0.0: validates a canonical document
and renders it as TXT or HTML, returning the file and its receipt as artifacts
([canonical-export.md](canonical-export.md)). A deployment with its own
`providers-config.yaml` must add the provider to serve it.

The `canonical-export-request@1` and `canonical-export-receipt@1` schemas move from
1.0.0 to 1.1.0. They add the optional `authorization.options.labels` for HTML;
requests and receipts valid under 1.0.0 stay valid.

A request may have up to 96 MiB and a receipt up to 100 MiB. An HTML export at the limit
takes the API process to about 0.8 GiB of memory. Requests above 16 MiB are served one at
a time in each process, from the read of the body until the files are stored; size the
host for 2 GiB in each API process. See [Size limits](canonical-export.md#size-limits).

## `document.export.docx@2` and `document.export.pdf_ua@2`

**Name version 1 if you send a Pandoc AST.** A call without a version now reaches
version 2, which takes a canonical document and refuses an AST with `invalid_input`
(reason `pandoc_ast_not_accepted`), before rendering:

- REST: add the form field `version=1`. CLI: `--capability-version 1`.
- MCP: tools always run the highest version, so an AST can no longer be rendered there.
- The Acessilia SDK names the version in every call and is not affected.

Version 1 of both stays published throughout 0.3.0 and may be withdrawn only in a later
release, after the Core uses version 2.

Version 2 validates the document as the TXT and HTML export does, builds the AST and, for
PDF/UA, tries a bounded recovery for formulas LaTeX refuses, in one request of up to 600 s.
The PDF/UA sidecar can identify refused formula indices in a bounded draft compilation, so
the Toolbox can preserve the other formulas within the requested render budget. If the draft
cannot identify them or the budget ends, the accepted file may show valid formulas as text
too. The receipt records the exact formulas shown as text. Update the sidecar with the
Toolbox to use the diagnosis ([canonical-render.md](canonical-render.md)).

**Quotes in PDF/UA, versions 1 and 2.** Straight quotes, backticks and `<<` are printed as
received. They became typographic characters, so code copied from the PDF did not run.

**Table captions in PDF/UA, versions 1 and 2.** A caption is printed as received. LaTeX no
longer adds "Table 1:" before it, so a caller of version 1 that sends a caption without a
number and wants one must write it in the caption. In the structure tree the caption is now
a `Caption` element of its table; it was tagged as a column header
([pdf-ua-export.md](pdf-ua-export.md#table-captions)).

## `document.table.normalize`: provider 1.0.1

`normalize_structured` corrects a model reading that marks every cell of a table as a
header, so values are no longer announced as headers of other values. The leading rows
stay as column headers and the other cells become data; the rule is in
[document.table.normalize](table-normalize.md#normalize_structured). It applies to both
contract versions. Other readings, the schemas and the other operations are unchanged. The
provider `docstruct-tables` goes from 1.0.0 to 1.0.1, so cached results are computed again.

## `document.canonical.prepare@1`: composition 1.1.0

A caption that the extraction ties to one table of the same page goes into
`table_ast.caption`, so the exports print it as the caption of that table. It was a
paragraph beside it. The caption's element is reported in `omitted` with the new reason
`table_caption`. A table with several captions, or with another one of its own, keeps them
as paragraphs ([canonical-prepare.md](canonical-prepare.md)).

**Update the Core first**: it must already be running 0.3.85 or newer. An older one refuses
the answers of this composition, and every job fails.

## `document.visual.context@1`: `check_formula_reading`

A new operation separates the equation number of a formula a vision model read and compares
the reading with the text layer ([visual-context.md](visual-context.md#check_formula_reading)).
The other operations do not change. **Update the Toolbox before the Core**: an older one
refuses the operation.

## Object markers in the four exports

`document.export.canonical@1`, `document.export.docx@2` and `document.export.pdf_ua@2`
accept the optional `authorization.options.object_markers`, which encloses each picture,
table and formula in markers such as `[image]` and `[/image]`
([canonical-export.md](canonical-export.md#object-markers)). Requests without it render the
same bytes. The request and receipt schemas move to 1.2.0 and 2.1.0, and what was valid
stays valid.

**Update the Toolbox first**: an older one refuses a request with the option.

## A title that is also the first heading is printed once

In DOCX and PDF/UA, a title with the same text as the heading that opens the body was printed
twice in a row, and a screen reader said it twice (A11yDevs/acessilia#1315). Only the heading is
printed now. The title stays in the file's metadata. It is still printed when it differs, when it
or the heading is not plain text (a formula, a note, a link), or when something else is printed
between them, such as a subtitle ([pdf-ua-export.md](pdf-ua-export.md#title)).
This holds for versions 1 and 2 of both capabilities. The `pdf-ua-render` sidecar goes from
1.1.0 to 1.2.0, so files cached under 1.1.0 are rendered again. The cache key and the `toolchain`
of the results now have the digest of each template and filter that shapes the format. The Core does not change, and
the Toolbox and the sidecar can be updated or returned in any order.

## Docstruct 0.6.8

The pinned `acessilia-docstruct` moves from 0.6.7 to 0.6.8. In the TXT, and in the MP3 made
from it, a caption with no space after the colon of its label ("Tabela:Chuva") gets no second
label (A11yDevs/acessilia#1312). The content of HTML, DOCX and PDF/UA does not change.

The audit examines the header the exports use, which is the first row when the reading marks
none, so it now warns about unnamed columns in those tables too. A header cell that spans down
into a shorter body row has the same warning. It does not block the export, and the receipt
lists it under `warnings`. No contract, schema or composition revision changes.

**Update the Core first**: it must already be running 0.3.87 or newer (A11yDevs/acessilia#1313).
An older one refuses the canonical document, the exports, the fusion candidates and the text
normalization of this release.

**Rollback:** return the Toolbox to 0.6.7 first, and keep the Core at 0.3.87 or newer, in every
replica and worker. The Core may go below 0.3.87 only when no unfinished job can still recover
an answer made under 0.6.8. This is not only about fusion candidates: the canonical document,
each export and the text normalization are durable operations too. A resumed job that asks the
same again names the operation it had admitted, and the Toolbox returns the retained answer,
which still names 0.6.8, even after it went back to 0.6.7. The older Core refuses that answer
and the job fails. The execution cache does not matter here: it is separated by version, and the
identity of an operation is not. Let those jobs finish or cancel them first. If you cannot
confirm that none is left, do not roll the Core back, and do not delete journals or retained
results to get around the refusal.

## Docstruct 0.6.7

The pinned `acessilia-docstruct` moves from 0.6.6 to 0.6.7. In the TXT of a Portuguese
document, and in the MP3 made from it, the labels of a table are in Portuguese ("Linha 1:"),
not in English ("Row 1:"). A caption that starts with its own label ("Tabela 1. ...") gets no
other, in any language, unless no space follows its colon ("Tabela:Chuva", fixed in 0.6.8). The content of HTML, DOCX and PDF/UA does not change.

The audit changes in the four formats: a table with text under a column that has no header,
after the first named one, now gets the warning that rows of different widths already had. It
does not block the export. The receipt lists it under `warnings`. No contract, schema or
composition revision changes.

**Update the Core first**: it must already be running 0.3.86 or newer (A11yDevs/acessilia#1311).
An older one refuses the canonical document, the exports, the fusion candidates and the text
normalization of this release. The Toolbox can return to 0.6.6 while the Core stays; the Core
must not go below 0.3.86 while this Toolbox is running or while an unfinished job can recover
an answer made under 0.6.7, of any capability (see the rollback of 0.6.8 above).

## Docstruct 0.6.6

The pinned `acessilia-docstruct` moves from 0.6.5 to 0.6.6. The caption of a table now
reaches DOCX and PDF/UA; before, only TXT and HTML had it. TXT and HTML do not change. No
contract, schema or composition revision changes.

**Update the Core and the PDF renderer first.**

- The Core in use must already be running 0.3.83 or newer (A11yDevs/acessilia#1303). An
  older one refuses the canonical document, the exports, the fusion candidates and the text
  normalization of this release.
- The `pdf-ua-render` sidecar must be the one of this release. With an older one, a caption
  that has its own number gets a second one from LaTeX, and is tagged as a column header.

The order of deployment, the rollback and the separation between cache and retained
results are the ones described below for 0.6.4, with these versions: the Toolbox can
return to 0.6.5 while the Core stays, and the Core must not go below 0.3.83 while this
Toolbox is running or while an unfinished job can recover an answer made under 0.6.6, of any
capability (see the rollback of 0.6.8 above). The
`pdf-ua-render` sidecar must not go back alone either: return the Toolbox first, or both
together. On a server that follows `develop`, the update takes the Toolbox and its running
sidecars to the same commit, once all their images are published.

## Code listings read by Docling keep their lines

`document.structure.extract` with Docling returned each code listing as one line. For a PDF
with a text layer, the listing now has the lines, the indentation and the blank lines of the
page, when the PDF has the same characters as Docling's text (whitespace, line-end hyphens
and Docling's own replacements aside). In every other case, a scanned page for one, the text
stays as Docling gave it. The recorded options gain `code_lines`, so earlier cached
extractions are not reused.

## Characters of a symbol font keep their meaning

Many PDFs draw `⋅`, `×` or a bullet with the Symbol or Wingdings font and give the font's own
code as text, such as `U+F0D7`. No screen reader says such a code, and a PDF/UA with one is
refused by veraPDF (ISO 14289-1, 7.21.8). For a PDF, `document.structure.extract` with Docling
now puts the Unicode character in its place, by the font that the PDF names. A code of any
other font stays as it came. The recorded options gain `symbol_fonts`, so earlier cached
extractions are not reused.

## A long code token is no longer cut in PDF/UA

A code token wider than the page, such as a long URL or a hash, ran past the edge and lost its
end with no notice (#370). It now goes on in the next row. A small corner drawn at the break,
outside the text, shows that the token goes on, and screen readers get it whole through
`/ActualText`. The digest of the template changes, so earlier cached PDF/UA files are not
reused.

## Docstruct 0.6.5

The pinned `acessilia-docstruct` moves from 0.6.4 to 0.6.5. A canonical document with a
table of uneven rows, or with a code block without indentation, is now exported, and the
receipt names the finding under `warnings`. 0.6.4 refused the whole document. In TXT, a
table header that labels no complete row now has its own lines; part of its text could be
lost before. No contract, schema or composition revision changes.

**Update the Core first.** The Core in use must already be running 0.3.78 or newer
(A11yDevs/acessilia#1290). An older one refuses the canonical document, the exports, the
fusion candidates and the text normalization of this release. It should also have
A11yDevs/acessilia#1297, which shows the warning to a user who gave no e-mail.

The order of deployment, the rollback and the separation between cache and retained
results are the ones described below for 0.6.4, with these versions: the Toolbox can
return to 0.6.4 while the Core stays, and the Core must not go below 0.3.78 while this
Toolbox is running or while an unfinished job can recover an answer made under 0.6.5, of any
capability (see the rollback of 0.6.8 above).

## Docstruct 0.6.4

The pinned `acessilia-docstruct` moves from 0.6.3 to 0.6.4. Results cached by
in-process Docstruct capabilities under 0.6.3 are not reused. Of the functions the
Toolbox calls, only the canonical export changes its output: code inside a note or
warning is kept as code.

**Update the Core first.** The Core in use must already be running both changes;
merging them is not enough:

| Core change | Without it |
|---|---|
| A11yDevs/acessilia#1247 | every `document.fusion.candidate@1` result of this release is refused ("Unsupported Docstruct runtime version") |
| A11yDevs/acessilia#1248 | every `document.text.normalize@1` result of this release is refused by the SDK |

Order of deployment:

1. Deploy the Core with both changes. It accepts Docstruct 0.6.3 and 0.6.4, so it
   works with the Toolbox before and after this update.
2. Let running operations finish. Without the durable store
   ([durable-operations-store.md](durable-operations-store.md)), operations live in
   the process: restarting the container loses them and their deduplication.
3. Deploy this Toolbox. On a server that follows `develop`
   ([auto-update.md](auto-update.md)), merging is deploying.

Rollback: the Toolbox can return to 0.6.3 while the Core keeps both changes. Do not
roll the Core back to a version without them while this Toolbox is running, or while
it can still recover an answer produced under 0.6.4, of any capability (see the rollback
of 0.6.8 above).

Cache and retained results are different. A cache entry written under 0.6.3 is not
reused: the same request runs again under 0.6.4. A result already retained, by the
Core or by the durable store, is returned as it was stored and still names 0.6.3.

## `document.fusion.compare@1`: provider 1.1.1

`rescue_omitted` no longer returns the same omitted text twice in one page. A donor
is dropped when a donor already selected has the same text (case and spaces folded)
and their boxes overlap by at least the pairing threshold (IoU 0.3), or are the same
valid box when the page size is unknown. The same text in two regions, or without
usable boxes, is still returned each time, so legitimate repetitions stay. The rule is
in [Dual-source fusion comparison](fusion-compare.md#rescue_omitted-deduplication).

The request and result schemas are unchanged. The provider `docstruct-fusion` goes from
1.1.0 to 1.1.1, so results cached under 1.1.0 are computed again.

## `math.convert@2` and `math.verbalize@2`

Both capabilities gain version 2 (`capabilities/math.convert.v2.yaml`,
`capabilities/math.verbalize.v2.yaml`). Version 1 stays published and
unchanged, and the output schemas `artifact/mathml@1` (`schemas/mathml@1.json`)
and `artifact/verbalized@1` (`schemas/verbalized@1.json`) are the same for both
versions.

**A request that names no version, including every MCP call, now runs version 2
rather than version 1.** MCP tools take no version argument, so MCP clients
always get version 2. REST (`POST /v1/capabilities/{capability_id}:execute` with
`version=1`) and CLI (`acessilia-toolbox execute --capability-version 1`)
clients can still name version 1 explicitly to get the previous behavior.

In version 2 (`math.convert` with `direction=latex-to-mathml`, the default, and
`math.verbalize`):

- one outer delimiter pair is stripped and whitespace is collapsed before
  conversion;
- recognized `\operatorname` names get their canonical spelling;
- an expression left empty after stripping delimiters is rejected with
  `invalid_input` (HTTP 400);
- the response `latex` field is this prepared form, not the raw input as in
  version 1;
- `math.verbalize` (in `pt-BR`) additionally rewrites recognized operators into
  their speech form before synthesis; this rewrite never appears in `latex`.

Unchanged:

- `mathml-to-latex` in `math.convert` is unchanged from version 1.
- Version 1 remains published and callable by explicit version (`version=1` or
  `--capability-version 1`).
