# Tools and Providers

## Overview

The Toolbox exposes capabilities, not vendor APIs. Providers marked
**[implemented]** are wired in `providers-config.yaml`; the rest remain
roadmap candidates. **[deprecated, #N]** marks a capability still wired and
executable, without a known consumer in the Acessilia Core, that a later
release removes (issue #N).

| Family        | Capability examples                                     | Providers                                  | Status        |
|---------------|---------------------------------------------------------|--------------------------------------------|---------------|
| Document AI   | `document.structure.extract`, `document.layout.analyze` | docling-serve, MinerU                      | [implemented] |
| OCR           | `document.ocr`                                          | docling-serve, MinerU (PaddleOCR, Surya: roadmap) | [implemented] |
| PDF           | `pdf.split`, `pdf.render` (v2: clip, `max_side`, PNG/JPEG; [pdf-render.md](pdf-render.md)), `document.text.spans` ([text-spans.md](text-spans.md)) | PyMuPDF | [implemented] |
| Tables        | table extraction inside `document.structure.extract`    | Docling (TableFormer), MinerU              | [implemented] |
| Conversion    | `document.convert`                                      | Pandoc                                     | roadmap       |
| Mathematics   | `math.recognize` (v2: outcome, ranked candidates and provenance, [math-recognition.md](math-recognition.md)), `math.convert` (v2: absorbs delimiter stripping and named-operator normalization), `math.verbalize` (v2: same, plus pt-BR speech rewrite) | rapid-latex-ocr, docling-serve, PP-FormulaNet, math-speech (MathJax, MathCAT) | [implemented] |
| Media triage  | `media.inspect`                                         | pure-python (Pillow, in-process, optional extra) | [implemented] |
| Music         | `music.omr`                                             | homr (in-process), Audiveris (sidecar)     | [implemented] |
| Page layout   | `image.page.orient`                                     | RapidOCR (sidecar)                         | [implemented] |
| Vision-language | `document.ocr.page`, `document.adjudicate.page`, `document.adjudicate.region`, `table.recognize` | OpenAI-compatible VLM server (llama.cpp, vLLM) | [implemented] |
| Chemistry     | `chem.recognize`, `chem.convert`                        | docling-serve VLM (Granite Vision), pure-python mhchem | [implemented] |
| Accessibility | `accessibility.mark`                                    | pure-python (in-process)                   | [implemented] |
| PDF/UA        | `document.export.pdf_ua` (v2: from a canonical document, [canonical-render.md](canonical-render.md)), `pdf.validate.pdf_ua` (v2: Acessilia PDF/UA-1 supplement; [pdf-ua-validation.md](pdf-ua-validation.md)) | Pandoc + TeX Live, veraPDF (sidecars) | [implemented] |
| DOCX          | `document.export.docx` (v2: from a canonical document, [canonical-render.md](canonical-render.md)) | Pandoc (PDF/UA sidecar)                    | [implemented] |
| Canonical export | [`document.export.canonical@1`](canonical-export.md) (TXT and HTML) | docstruct-export (in-process) | [implemented] |
| Code          | `code.normalize`                                        | pure-python (in-process)                   | [implemented] |
| Text          | `text.postprocess`                                      | pure-python (in-process)                   | [implemented] |
| Normalization | [`document.text.normalize@1`](text-normalization.md)    | docstruct-text (bounded batch, in-process) | [implemented] |
| Unicode repair | [`document.text.repair_unicode@1`](unicode-repair.md)  | docstruct-text (bounded batch, in-process) | [implemented] |
| Structure repair | [`document.structure.repair@1`](structure-repair.md) | docstruct-structure (bounded batch, in-process) | [implemented] |
| Structure arrangement | [`document.structure.arrange@1`](structure-arrange.md) | docstruct-arrange (in-process) | [implemented] |
| Canonical assembly | [`document.canonical.prepare@1`](canonical-prepare.md) | docstruct-canonical (in-process) | [implemented] |
| Visual context | [`document.visual.context@1`](visual-context.md) | docstruct-visual (in-process) | [implemented] |
| Table normalization | [`document.table.normalize@1`](table-normalize.md), [`@2`](table-normalize.md#version-2) | docstruct-tables (in-process) | [implemented] |
| Inline math | [`document.math.mark_inline@1`](inline-math.md) | docstruct-math (in-process, PyMuPDF span extraction) | [implemented] |
| Repetition    | [`document.text.guard_repetition@1`](text-repetition-guard.md) | docstruct-repetition (bounded batch, in-process) | [deprecated, #194] |
| Fusion        | [`document.fusion.candidate@1`](fusion-candidate-f1b.md) | docstruct-fusion (bounded mono/dual composition, in-process Docstruct) | [implemented] |
| Fusion compare | [`document.fusion.compare@1`](fusion-compare.md) | docstruct-fusion (bounded dual-source comparison, in-process Docstruct) | [implemented] |
| Datasets      | `dataset.list`, `dataset.get_item`, `dataset.sync`, ... | GitHub, HuggingFace (in-process, optional) | [implemented] |
| Artifacts     | `artifact.store`, `artifact.retrieve`                   | MinIO, S3                                  | [implemented] |
| Cache         | `cache.get`, `cache.put`                                | Valkey, Redis                              | [implemented] |
| Metadata      | `artifact.metadata.extract`                             | ExifTool                                   | roadmap       |
| Security      | `artifact.scan`                                         | ClamAV                                     | roadmap       |
| Speech        | `speech.recognize`, `speech.synthesize`                 | sherpa-onnx, whisper.cpp, Piper            | roadmap       |

## Docling / docling-serve

The original Structure Extractor established a useful pattern: run
Docling externally through docling-serve to isolate PyTorch/model
dependencies and allow independent scaling. The Toolbox should retain
this approach, but Docling becomes one provider of normalized
capabilities.

In `document.structure.extract`, `DoclingProvider` keeps extraction
structural (#169): `do_formula_enrichment` defaults to `false` so
specialized `math.recognize` providers handle formulas, while
`do_table_structure` (`true`) and `table_mode` (`accurate` in
`providers-config.yaml`) remain enabled until `table.recognize@2` (#170).
The adapter sends every option it runs with, its own defaults included, so
none depends on how the sidecar was configured: `docling-serve` lets a
deployment choose another default pipeline. `pipeline` defaults to
`standard`, and code, picture and chart enrichment are always sent as
`false` and cannot be requested. The merged effective options are recorded in
`extractor.configuration` in the normalized manifest and bound into the
execution cache key.

Docling joins the lines of every region with a space, code included. For a PDF, the
adapter reads each code listing again from the PDF's own text layer (PyMuPDF) and keeps
its lines, indentation and blank lines when both texts have the same characters. It
recognizes nothing: a scanned page keeps Docling's text. The option `code_lines` records
the step; it is not sent to `docling-serve`.

In the same way, the adapter names the characters that a PDF draws with the Symbol or
Wingdings font and gives as private use codes: `U+F0D7` in Symbol becomes `⋅`. A code of any
other font, or one without a Unicode equivalent, stays as it came. The option `symbol_fonts`
records the step.

`docling-layout` and `docling-ocr` also send `pipeline: standard` and turn off the
enrichments they do not use (`do_formula_enrichment`, `do_code_enrichment`,
`do_picture_classification`, `do_picture_description` and `do_chart_extraction` as
`false`), so neither depends on the sidecar's default pipeline and no request can change
them. They are bound into the execution cache key: a result cached before they were sent
is not reused. Their results do not list the options, because these two capabilities return
a layout or a text, not a manifest with an `extractor`.

Potential capabilities:

``` text
document.structure.extract
document.layout.analyze
table.extract
```

## MinerU

MinerU can provide overlapping document-understanding capabilities.
Overlap is useful for experimentation, fallback, and explicit agent
policy, but providers are interchangeable only when they satisfy the
same capability contract.

The MinerU 4 sidecar runs `mineru-kit api-server --tier basic` (ONNX on
CPU, Torch on GPU). On MinerU 4, `/v1/file_parse` is tier-driven rather
than accepting legacy 2.1 boolean switches: `--tier basic` executes
small-model layout detection, OCR (`ocr_mode: auto`), table HTML
extraction, and equation recognition (LaTeX) on the server. To keep
`document.structure.extract` structural (#169), `MineruProvider` defaults
`formula_enable` to `false` as a **normalization retention policy**: it
omits basic-tier LaTeX from block-level `formula` elements while
preserving their detected bounding boxes and reading order so specialized
`math.recognize` providers compete. Inline `equation_inline` spans
embedded inside prose paragraphs remain in text because DocVortex does
not provide standalone crop geometry for them. Set `formula_enable: true`
in descriptor config or request parameters to retain block-level LaTeX.
Sibling `mineru-layout` and `mineru-ocr` adapters keep
`formula_enable: true` by default so their contracts are unchanged. Table
structure (`table_enable: true`) stays on until `table.recognize@2`
(#170), and requesting `table_enable: false` is explicitly rejected. As
with Docling, merged effective options (`tier`, `ocr_mode`,
`formula_enable`, `table_enable`, and optional `page_range`) are recorded
in `extractor.configuration` and bound into the execution cache key.

### Recognition before the core's first plan

The core extracts before its first plan, when content may be obtained but not
recognized. What the published `document.structure.extract` profiles
(`providers-config.yaml` and `deploy/`) guarantee is not the same for both
providers:

- **Docling** is asked not to recognize: the request turns the enrichments off
  and names the standard pipeline.
- **MinerU** does recognize formulas while it runs, because the `basic` tier has
  no switch for it. The guarantee is about the result: a block-level formula
  comes back as a region, without its LaTeX. A formula inside a sentence is an
  exception and keeps its LaTeX, since dropping it would remove part of the
  sentence and it has no region of its own to be recognized later.

`tests/unit/test_extraction_profiles.py` checks the published options, the
request sent to Docling and the document returned for MinerU, on fake sidecars.
A new option fails there until it is classified. A deployment with its own file
is not covered: the `extractor.configuration` of its results shows the options it
ran with.

## OCR

OCR should be independently addressable rather than hidden only inside
document-understanding providers. This makes scanned-document pipelines
composable and enables controlled comparisons.

## Pandoc

Pandoc is a strong candidate for deterministic document conversion. It
should be treated as a renderer/converter rather than the canonical
internal document representation.

## Mathematics

Separate concerns:

``` text
math.recognize : image -> LaTeX (docling-serve, PP-FormulaNet, RapidLaTeXOCR)
math.convert   : LaTeX -> MathML (math-speech, MathJax); MathML -> LaTeX (in-process mapper)
math.verbalize : LaTeX -> pt-BR speech (math-speech, MathJax + MathCAT)
```

`math.recognize` has three providers. `pp-formulanet` runs PaddleOCR's
PP-FormulaNet_plus-M on CPU and is the recommended chip model: it is 2D-aware,
so matrices and vector notation survive recognition. `rapid-latex-ocr` is the
lighter, faster alternative, but its 1D decoder collapses matrices and drops
accents such as `\vec`. `docling-math` goes through docling-serve and is meant
for formula groups found in a document, not for a cropped chip.

These capabilities accept `artifact/latex@1`, a JSON object carrying the
expression under `latex`:

``` json
{ "latex": "x^2+1" }
```

`text/plain` is accepted too, and then the body is the expression itself. The
JSON form is the one to prefer: it is the declared schema and it leaves room for
`confidence`, `page` and `bbox` when the expression came from recognition.

Note: UniMERNet — the formula recognition model used internally by
MinerU's pipeline backend — is reached through `document.structure.extract`
and `math.recognize` (docling-math); the Toolbox does not run it as a
standalone service.

## Tables

Table extraction is exposed through `document.structure.extract` with
Docling's TableFormer model. The `table_mode` option (`fast` |
`accurate`) can be set in the provider's `config` (providers-config.yaml)
or overridden per request via the `table_mode` parameter. Setting
`pipeline: vlm` (optionally with `vlm_engine`) switches docling-serve to
the Granite Vision backend.

## Table normalization (`document.table.normalize`)

Deterministic table evidence composed in process by the `docstruct-tables`
provider (`1.0.0+`). It never replaces a table or decides a review
(A11yDevs/acessilia#1135). Two versions are published; the full contract is in
[table-normalize.md](table-normalize.md).

``` text
document.table.normalize : table text/AST -> garble assessment, backfilled AST,
                           normalized AST or reread metrics (one operation per request)
```

Both versions carry the same four operations, discriminated by `operation`:
`assess_garble`, `backfill_from_text`, `normalize_structured` and
`compare_reread`. A request and its result name their version in `contract`
(`table-normalize@1` or `table-normalize@2`); a client that names no version
receives the latest one, `@2`.

| Version | Status | Request / result | What it adds |
|---|---|---|---|
| [`@1`](table-normalize.md) | published, stable, unchanged | `table-normalize-request@1` / `table-normalize-result@1` | The original contract. |
| [`@2`](table-normalize.md#version-2) | published, latest | `table-normalize-request@2` / `table-normalize-result@2` | The complete span extent of the logical grid, and the `assess_garble` batch ceiling. |

Limits shared by both versions: 500 tables per `assess_garble` request,
100,000 logical grid cells per table (rows times columns of the normalized
grid, in every operation), 1,000 summed `colspan` per row, `rowspan`/`colspan`
10,000/1,000, an 8 MiB request and a 30 s execution budget.

`@2` adds one limit, scoped to `assess_garble`:

- **100,000 materialized AST cells per batch (provisional).** It counts the
  explicit cell records a request carries in `header`, `body` or `footer` of a
  `table_ast`, not the grid positions implied only by spans. A batch over it is
  one `400 invalid_input` with `details.reason =
  "batch_materialized_cells_exceeded"`, `details.max_materialized_cells` and
  `details.materialized_cells`; no table is assessed and no result is partial.
  The ceiling is aggregate: many small tables can exceed it together while each
  stays far below the per-table grid limit. The 100,000 value is provisional
  because the host factor is not calibrated and the representative D12
  measurement is still outstanding.
- The per-table logical grid is the complete span extent: virtual rows a
  trailing `rowspan` implies after the last supplied row of a section, and
  empty rows covered by a span, also count. A sparse table `@1` accepted can
  therefore be over the limit in `@2`.

`backfill_from_text`, `normalize_structured` and `compare_reread` are not
covered by the batch ceiling; they keep their behavior. The maintainer
disposition is recorded in
[A11yDevs/acessilia#1135 comment 7629816965](https://github.com/A11yDevs/acessilia/issues/1135#issuecomment-7629816965),
and the delivery in
[acessilia-toolbox PR #316](https://github.com/A11yDevs/acessilia-toolbox/pull/316).

## Music (optical music recognition)

``` text
music.omr : sheet-music image/PDF -> MusicXML or MEI
```

Two interchangeable providers:

- `audiveris` — HTTP adapter for the `audiveris-serve` sidecar container
  (Java Audiveris + Tesseract behind a small REST wrapper). Configure via
  `AUDIVERIS_SERVE_URL`. **This is the only provider usable in the published
  image**: build the sidecar with
  `docker build -f docker/audiveris-serve.Dockerfile -t audiveris-serve:latest .`
  and start it with `docker compose up -d audiveris-serve`.
- `homr` — runs the homr Python package in-process (install the
  `music` extra: `pip install .[music]`). Only viable for a local, derived
  install: `homr` depends on `rapidocr`, which the Delivery guardrail forbids in
  the published image, so the `music` extra can never be part of it. The
  adapter keeps its fixed identity (`0.1.0`) separate from the installed
  `homr` distribution (`homr.engine`) and the memoized SHA-256 fingerprint
  of already-present local checkpoints inside the installed `homr` package
  root (`homr.model`), reporting both in `versions()`,
  `configuration.component_versions`, and cache keys without starting
  inference or downloading weights (`unavailable` when absent, `unknown`
  when checkpoints are absent, unreadable, or symlinked; unverified
  engine/model identities bypass cache reuse and writes).

Audiveris is a desktop application: the sidecar runs it in batch mode under
Xvfb, and it exports compressed MusicXML (`.mxl`), which the sidecar unpacks
before returning the score.

## Page orientation

``` text
image.page.orient : raster page image -> detected angle, optionally upright image
```

A single provider, `rapidocr-orient`, runs RapidOCR with ONNX Runtime in a
sidecar container (`docker/rapidocr-orient.Dockerfile`). Configure the endpoint
with `RAPIDOCR_ORIENT_URL`.

Detection combines the OCR angle classifier — which resolves the 180° case that
horizontal geometry cannot reveal — with a comparison of how well the page reads
at 0°, 90° and 270°.

Set `parameters={"auto_rotate": true}` when extracting structure from an image to
run this as opt-in preprocessing. The decision is recorded in
`provenance.orientation`; if the sidecar is unavailable the extraction continues
unrotated. See [rapidocr-orient.md](rapidocr-orient.md).

## PDF/UA export

``` text
document.export.pdf_ua@1 : Pandoc JSON AST -> tagged PDF/UA-1, stored as an artifact
```

A single provider, `pandoc-pdf-ua`, calls the `pdf-ua-render` sidecar
(`docker/pdf-ua-render.Dockerfile`), which pins Pandoc and a frozen TeX Live
release. Configure the endpoint with `PDF_UA_RENDER_URL`. The PDF is returned by
reference, so the capability needs an artifact store. See
[pdf-ua-export.md](pdf-ua-export.md).

## DOCX export

``` text
document.export.docx@1 : Pandoc JSON AST -> Word document, stored as an artifact
```

The `pandoc-docx` provider calls the `/render/docx` route of the same
`pdf-ua-render` sidecar, which runs its pinned Pandoc with `--sandbox` and no
TeX. The DOCX is returned by reference. See [docx-export.md](docx-export.md).

## PDF/UA validation

``` text
pdf.validate.pdf_ua : PDF -> PDF/UA-1 (or PDF/UA-2) validation report
```

A single provider, `verapdf`, calls the `verapdf-validate` sidecar
(`docker/verapdf-validate.Dockerfile`), which pins the veraPDF CLI. Configure
the endpoint with `VERAPDF_VALIDATE_URL`. A non-compliant PDF is a successful
result whose report lists the failed rules. Version 2 (the default; version 1
stays published) additionally reports the Acessilia PDF/UA-1 supplement, a
second veraPDF profile covering Matterhorn Protocol checks the published
PDF/UA-1 profile does not run (A11yDevs/acessilia-toolbox#124). See
[pdf-ua-validation.md](pdf-ua-validation.md).

## Vision-language model

``` text
document.ocr.page          : page image -> Markdown transcription, finish reason
document.adjudicate.page   : page image + two candidate transcriptions -> p(second is more faithful)
document.adjudicate.region : region crop + OCR hypotheses -> exact transcription ("" when unreadable)
table.recognize            : table crop (+ provider tables as hints) -> greedy + seeded HTML generations
```

One adapter, `OpenAiCompatibleVlmProvider`
(`src/acessilia_toolbox/providers/openai_vlm.py`), serves the four
capabilities from any server that implements `POST /v1/chat/completions` with
image inputs: llama.cpp's `llama-server`, vLLM, and others. The provider entry
`qwen3-vl-8b` in `providers-config.yaml` points it at the production server
through `VLM_SERVE_URL` (use the internal network address, not a public
hostname) and sends `VLM_API_KEY` as a Bearer token when it is set.

The prompts and sampling are the ones validated in the Dr.DocBench experiments
(`scripts/drbench/experiments` in the core repository): page prompt v1 at
temperature 0; the judge asks both candidate orders with one output token and
`top_logprobs`, and averages them to cancel position bias
(`docstruct.fusion.judge`); the region prompt lists the providers' hypotheses;
the table prompt asks for one greedy and `samples` seeded generations
(`vlm_tables.py`).
The adapter returns this **evidence only**. Thresholds and the select, replace
or drop decisions belong to the agentic core.

Request `parameters`, as the core's clients send them:

| Capability | Parameter | Meaning |
|---|---|---|
| `document.ocr.page` | — | None used; the prompt is language-agnostic, so the client's `language` is ignored |
| `document.adjudicate.page` | `candidate_a`, `candidate_b` (required) | The two transcriptions; the output's `pB` is the debiased probability that `candidate_b` is more faithful |
| | `prompt` | Judge prompt variant: `base` (default), `para` (adds block structure) or `err` (counts errors) |
| `document.adjudicate.region` | `candidates` (required) | List of OCR hypotheses for the crop; empty strings are skipped |
| `table.recognize` | see below | |

Provider `config` keys:

| Key | Default | Meaning |
|---|---|---|
| `model` | — (required) | Model id the server serves |
| `api_key` | empty | Bearer token |
| `max_concurrency` | 4 | Requests in flight, shared by all instances of the provider in one process; match the server's parallel slots (divide them among workers if the Toolbox runs more than one). The shipped `qwen3-vl-8b` sets 2, see [Production server](#production-server) |
| `page_max_tokens` | 4096 | Output limit of a page transcription |
| `judge_max_chars` | 14000 | Each judge candidate is cut to this length; both plus the image must fit the server's context |
| `region_max_tokens`, `region_max_chars` | 1024, 1800 | Region output limit and per-hypothesis cut |
| `top_logprobs` | 20 | Log-probabilities requested for the judge token |
| `page_sampling` | `{}` | Extra sampling keys for page requests, in the server's own naming (`repeat_penalty` for llama-server, `repetition_penalty` for vLLM) |
| `table_max_tokens`, `table_hint_chars` | 6000, 6000 | Output limit of each table generation and per-hint cut |
| `table_max_samples` | 8 | Largest `samples` a request may ask for |
| `slot_wait_seconds` | `timeout_seconds` | How long a [VLM gateway](api.md#vlm-chat-gateway) chat or synchronous capability call waits for a slot before a timeout |
| `request_body` | `{}` | Keys set in the body of every request, gateway chats included, over what the caller sent |

`table.recognize` exists to test the table specialist, which the Dr.DocBench
experiments rejected (TEDS 69.13 to 64.75 with Qwen3-VL-32B) without isolating
why. Its parameters expose the experiment's choices so they can be varied:

| Parameter | Default (as in the experiment) | Alternative to test |
|---|---|---|
| `hints` / `use_hints` | providers' tables shown | `use_hints: false` — no anchoring on provider errors |
| `header_cells` | `th` | `td` — header tag the evaluator may not normalize |
| `samples`, `temperature`, `top_p`, `seed` | 3, 0.7, 0.95, 0 | fewer samples, lower temperature |

Each generation reports its `finish` reason, so tables cut at the token limit
are visible. Samples are separate requests with consecutive seeds: reproducible
and cacheable, and independent of server support for `n > 1`. Selecting among
the generations and the providers' tables (the medoid by TEDS) is the caller's
step; a pool of one greedy plus several samples against two provider tables
favours the model's own cluster, which is one of the hypotheses to test.

The provider `version` names the served weights and is part of the cache key:
bump it when the server loads a different model. A request larger than the
server's context window fails with `400 invalid_input`; a server that returns no
log-probabilities, or none for the answers `1` and `2`, makes the judge fail
instead of guessing.

The experiments validated the judge and the page transcription on
Qwen3-VL-32B (FP8); the production server runs Qwen3-VL-8B (Q4_K_M) with 8192
tokens per slot. Results are expected to differ, so the core's thresholds must
be re-validated on this model before the methods that use these capabilities
are enabled.

### Production server

The production server is CPU-only (8 vCPUs, VM2) and runs as the systemd unit
`llama-server.service`, with the key in an `EnvironmentFile`
(`LLAMA_API_KEY`) instead of on the command line:

``` bash
llama-server -hf Qwen/Qwen3-VL-8B-Instruct-GGUF:Q4_K_M --alias qwen3-vl-8b \
  --host <internal address> --port 81 \
  --parallel 2 --ctx-size 16384 --threads 8 --image-min-tokens 1024 --metrics
```

The unit is versioned in `deploy/vlm-gateway/llama-server.service`, which
moves the server to loopback behind the [VLM gateway](#vlm-gateway). The two
sides must change together:

- `max_concurrency` of `qwen3-vl-8b` in `providers-config.yaml` must equal
  `--parallel` in the one Toolbox that calls the server: the gateway, once it
  is deployed. With more requests than slots, the extra requests queue inside
  llama-server, where the Toolbox's timeouts cannot see them.
- `--ctx-size` is the **total** KV cache, divided among the slots: 16384 over 2
  slots gives 8192 tokens per slot, which `page_max_tokens`, `judge_max_chars`
  and `table_max_tokens` are sized for. More room per slot means a larger
  `--ctx-size` and more RAM, not fewer slots. On this host, a larger cache,
  or a second model loaded beside it, pushed the weights into swap and
  stalled every request.

The limiter is the queue. A capability request and a gateway chat both wait up
to `slot_wait_seconds` (1800 s) for a slot. Either then gets
`timeout_seconds` (600 s) at the server.

On this host the server reads an image in about 33 s and generates 3 to 5
tokens/s (about 3 with both slots busy). The server sends nothing until the
answer is complete, so the Toolbox's client gives up on any request after
`timeout_seconds`: **no request holds a slot for more than about 600 s**, and
at 3 tokens/s that is about 1700 output tokens. The token budgets are bounded
by that, not only by their own value:

| Budget | Value | Time at 3 tokens/s (+ ~33 s for the image) |
|---|---|---|
| `page_max_tokens` | 2048 | ~12 min: a long page can time out (504) before it reaches `finish: "length"` |
| `table_max_tokens` | 3072 | ~17 min: a long table generation times out first |

So both slots free up at least once every ~600 s, and `slot_wait_seconds`
(1800 s) covers about three such turns. The wait can still run out when new
requests keep taking freed slots first, because the slot is not handed out in
arrival order. `table.recognize` makes 1 + `samples` sequential requests, each
taking a slot. A client that disconnects
does not free the slot until the server answers the request already running.

### VLM gateway

Staging and production share the model server. Each Toolbox limits only its
own requests, so two of them with `max_concurrency: 2` together sent the server
four requests for its two slots. The VLM gateway is one more Toolbox, in
gateway mode (`acessilia_toolbox.api.gateway_app:create_gateway_app`), on the
model server's host: the one client of llama-server, which moves to loopback.
Its limiter holds every environment to the server's slots, and nothing reaches
the server around it.

The environments' Toolboxes keep their `qwen3-vl-8b` provider and point it at
the gateway, which serves the same chat API under `/v1/vlm`:

| Setting | Environment Toolbox | Gateway |
|---|---|---|
| `VLM_SERVE_URL` / endpoint | `http://<gateway>:8002/v1/vlm` | `http://127.0.0.1:8080` |
| `VLM_API_KEY` | the gateway's `TOOLBOX_API_KEY` | llama-server's key |
| `VLM_MAX_CONCURRENCY` | 4: relay, do not queue | 2: `--parallel` |
| `VLM_TIMEOUT_SECONDS` | 2700: longer than the gateway's 1800 + 600 | 600 |
| `VLM_SLOT_WAIT_SECONDS` | 120: small, its worst case (120 + 2700) must fit the core's 3000 | 1800: the wait for one of the server's slots |

The provider's health check reaches `GET /v1/vlm/health` on the gateway.
`deploy/vlm-gateway/` has the compose file, the configuration, both systemd
units and the switch-over steps.

### Hosted model (OpenRouter)

`openrouter-qwen3-vl-8b` serves the same model from OpenRouter, for a deployment
that cannot wait for the CPU server. **It sends the images and texts of the
document to a third party**, so it is off by default: without
`TOOLBOX_OPENROUTER_VLM_ENABLED=true` it is absent from `/v1/providers` and a chat
that names it fails with `provider_not_found`.

- Set `TOOLBOX_OPENROUTER_API_KEY` too. The key stays in the Toolbox. The health
  check calls OpenRouter's `GET /v1/key`, which answers only to a valid key.
- Every request carries `provider.data_collection: deny`, whatever the caller
  sent: OpenRouter then uses only hosts that do not keep the data for training.
  With no such host available, the request fails.
- It is a provider of its own, so the core chooses it by name
  (`STAGING_TOOLBOX_VLM_PROVIDER` on staging) and its caches do not mix the two.
  Nothing falls back to it, or from it to `qwen3-vl-8b`: a refusal, such as a
  rate limit (429), reaches the caller as OpenRouter sent it.
- The page judge and the page transcription stay on `qwen3-vl-8b`. This provider
  declares only `document.adjudicate.region`, and with it on that capability has
  two providers, so a request must name one.

## Chemistry

``` text
chem.recognize : image -> reaction description + mhchem (docling-serve VLM)
chem.convert   : \ce{...} LaTeX -> structured reaction + pt-BR text (pure-python)
```

`chem.convert` takes the same `artifact/latex@1` payload as the math
capabilities, so the expression travels under `latex`:

``` json
{ "latex": "\\ce{CH4 + 2O2 -> CO2 + 2H2O}" }
```

`chem.recognize` uses docling-serve's VLM pipeline (Granite Vision) and
extracts `\ce{}` expressions from the model output. `chem.convert`
normalizes mhchem syntax (coefficients, charges, states of matter,
reaction arrows with conditions) into a structured form matching
`artifact/mhchem@1`, including a human-readable pt-BR rendering for
verbalization.

## Accessibility validators

Validation is valuable as deterministic feedback to agentic reflection
loops. A validator reports facts; the Agentic Core decides whether to
repair, retry, escalate, or request human review.

## Provider lifecycle

Starting/stopping heavy services may be exposed as an explicit
infrastructure capability or deployment concern. The Toolbox must not
autonomously unload a service when doing so would constitute an
application-level decision. Technical orchestration policies must be
explicit and observable.
