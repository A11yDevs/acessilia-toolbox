# Acessilia Toolbox

**A stateless, composable toolbox for exposing deterministic
capabilities to agentic systems via REST and MCP.**

[![CI](https://github.com/A11yDevs/acessilia-toolbox/actions/workflows/ci.yml/badge.svg)](https://github.com/A11yDevs/acessilia-toolbox/actions/workflows/ci.yml)
[![Delivery](https://github.com/A11yDevs/acessilia-toolbox/actions/workflows/delivery.yml/badge.svg)](https://github.com/A11yDevs/acessilia-toolbox/actions/workflows/delivery.yml)
[![GHCR](https://img.shields.io/badge/GHCR-acessilia--toolbox-blue?logo=github)](https://github.com/orgs/A11yDevs/packages?repo_name=acessilia-toolbox)

---

## Quick start

```bash
# 1. Install
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# 2. Start the extraction provider (Docker required)
# The image caches models under /opt/app-root/src/.cache/docling/models, so the
# volume is mounted there; /root/.cache/docling would stay empty.
docker run -d --name docling-serve -p 5001:5001 \
  -e DOCLING_SERVE_ARTIFACTS_PATH=/opt/app-root/src/.cache/docling/models \
  -v docling-models:/opt/app-root/src/.cache/docling \
  ghcr.io/docling-project/docling-serve-cpu:v1.37.0

# 3. Configure
export DOCLING_SERVE_URL=http://localhost:5001

# 4. Start the toolbox
uvicorn "acessilia_toolbox.api.app:create_app" --factory --host 0.0.0.0 --port 8002

# 5. Open Swagger UI
open http://localhost:8002/v1/docs
```

### Test in one command

```bash
# Health check
curl http://localhost:8002/v1/health

# List capabilities
curl http://localhost:8002/v1/capabilities | python3 -m json.tool

# Extract a document (replace with any PDF)
curl -X POST http://localhost:8002/v1/capabilities/document.structure.extract:execute \
  -F "file=@/path/to/document.pdf" \
  -F "language=pt-BR" | python3 -m json.tool | head -50
```

### No PDF at hand? Generate sample documents

```bash
python scripts/generate_samples.py
```

This creates four PDFs in `/tmp/`:

| File | Content | Purpose |
|---|---|---|
| `sample-simple.pdf` | One heading + one paragraph | Quick smoke test |
| `sample-report.pdf` | ~380 words, sections, numbers | Rich structure, metadata |
| `sample-mixed.pdf` | Lists, code block, headings | Element type diversity |
| `sample-multi-page.pdf` | 3 pages with unique content | Page-level extraction |

```bash
# Extract the report
curl -X POST http://localhost:8000/v1/capabilities/document.structure.extract:execute \
  -F "file=@/tmp/sample-report.pdf" \
  -F "language=en-US" | python3 -c "
import sys, json
r = json.load(sys.stdin)
for e in r['document']['elements']:
    print(f\"  [{e['type']}] {e['text']}\")
print(f\"  -> {r['provenance']['duration_ms']}ms via {r['provenance']['provider_version']}\")
"
```

Example output:

```
  [heading] Annual Report 2025
  [paragraph] This report summarizes the financial performance...
  [heading] 1. Executive Summary
  [paragraph] Revenue grew 15% year-over-year...
  [heading] 2. Financial Highlights
  [paragraph] Total assets: $18.7M  |  Net income: $3.2M  |  EPS: $1.45
  -> 2110ms via 1.32.0
```

---

## What is the toolbox?

A capability gateway. It exposes **what can be done** (extract structure,
OCR, store artifacts, validate accessibility) through a provider-neutral
interface, so agents and applications never couple to Docling, MinerU or
any other vendor.

| Concept | Meaning |
|---|---|
| **Capability** | Stable, provider-neutral operation (`document.structure.extract`) |
| **Provider** | External service that implements a capability (`docling-serve`) |
| **Toolbox** | Mediates between agents and providers — validates, routes, caches, normalizes |
| **Agentic Core** | Owns goals, planning, provider selection — **outside** the toolbox |

---

## Development

### From source (hot-reload)

For fast iteration with live code reloading:

```bash
# Terminal 1: providers via Docker
docker compose up -d docling-serve minio valkey

# Terminal 2: toolbox with hot-reload
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env.local
# Edit .env.local with real credentials (MINIO_ACCESS_KEY, MINIO_SECRET_KEY)
# and override URLs for localhost:
#   DOCLING_SERVE_URL=http://localhost:5001
#   MINIO_URL=http://localhost:9000
#   VALKEY_URL=redis://localhost:6379
./scripts/run-local.sh
```

> The `run-local.sh` script loads `.env.local` automatically. If you prefer to run
> `uvicorn` directly, ensure all env vars are exported first:
> ```bash
# export $(grep -v '^\s*#' .env.local | xargs)
# uvicorn acessilia_toolbox.api.app:create_app --factory --host 0.0.0.0 --port 8002 --reload
```

### Full Docker Compose (providers + toolbox)

```bash
cp .env.docker .env
docker compose --profile toolbox up --build -d
curl http://localhost:8002/v1/health
```

> O serviço `toolbox` usa o profile `toolbox` para não subir junto com os providers.
> Use `docker compose up -d docling-serve minio valkey` para rodar apenas os providers
> (ideal para hot-reload com a toolbox rodando localmente via `uvicorn --reload`).

📄 See [`docs/dev-workflow.md`](docs/dev-workflow.md) for detailed instructions.

### Auto-update (staging)

The staging server runs from a clone of this repository and auto-updates via a
systemd timer that checks for new images every 5 minutes:

```bash
cp .env.example .env    # fill in the credentials
./scripts/ops.sh auto-update setup
```

📄 See [`docs/auto-update.md`](docs/auto-update.md) for setup and management.

### CI/CD

| Workflow | Trigger | Action |
|---|---|---|
| **CI** | PR/push to `main`, `develop`, `release/**` | Lint + type check + pytest |
| **Delivery** | Push to `main`, `develop`, `release/**` | Build + smoke test + push to GHCR |
| **Release** | Tag `v*` | Build + push + GitHub Release |

📄 See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the Git Flow model.

---

## What it can do today

```mermaid
flowchart TB
    U[User] --> A[Agentic Core]
    A --> P[PDDL Planner]
    P --> A
    A -->|REST / MCP| T[Acessilia Toolbox]
    T --> D[docling-serve]
    T --> M[MinerU]
    T --> O[OCR]
    T --> S[MinIO]
    T --> C[Valkey Cache]
```

## What it can do today

| Capability | Providers (ids from `providers-config.yaml`) | Status |
|---|---|---|
| `document.structure.extract` | docling, nougat, mineru (teleocr: opt-in) | ✅ |
| `document.layout.analyze` | docling-layout, mineru-layout | ✅ |
| `document.ocr` | docling-ocr, mineru-ocr | ✅ |
| `pdf.split`, `pdf.render` (v1, v2), `document.text.spans` | pymupdf-pdf (in-process) | ✅ |
| `math.recognize` | docling-math, rapid-latex-ocr, pp-formulanet | ✅ |
| `math.convert`, `math.verbalize` | math-speech (MathJax + MathCAT sidecar) | ✅ |
| `audio.synthesize` | piper-tts (sidecar), edge-tts (in-process, off by default) | ✅ |
| `media.inspect` | pure-media-inspect (in-process, optional `media` extra) | ✅ |
| `music.omr` | homr (in-process, local installs only), audiveris (sidecar) | ✅ |
| `image.page.orient` | rapidocr-orient (sidecar, optional) | ✅ |
| `document.export.pdf_ua` | pandoc-pdf-ua (sidecar, optional; PDF returned as an artifact); [v2](docs/canonical-render.md) takes a canonical document | ✅ |
| `document.export.docx` | pandoc-docx (same sidecar, optional; DOCX returned as an artifact); [v2](docs/canonical-render.md) takes a canonical document | ✅ |
| [`document.export.canonical@1`](docs/canonical-export.md) | docstruct-export (TXT and HTML from a validated canonical document, in-process Docstruct); returned as artifacts; no Core consumer yet (acessilia#804) | ✅ |
| `pdf.validate.pdf_ua` | verapdf (sidecar, optional; PDF/UA-1 or PDF/UA-2 profile) | ✅ |
| `document.ocr.page`, `document.adjudicate.page`, `document.adjudicate.region`, `table.recognize` | qwen3-vl-8b (OpenAI-compatible VLM server, `VLM_SERVE_URL`) | ✅ |
| `chem.recognize` | docling-chem (Granite Vision VLM) | ✅ |
| `chem.convert` | pure-chem (in-process, mhchem) | ✅ |
| `code.normalize` | pure-code (in-process) | ✅ |
| `text.postprocess` | pure-text (in-process) | ✅ |
| [`document.text.normalize@1`](docs/text-normalization.md) | docstruct-text (bounded batch, in-process Docstruct) | ✅ |
| [`document.text.guard_repetition@1`](docs/text-repetition-guard.md) | docstruct-repetition (bounded batch, in-process Docstruct); deprecated, no known consumer in the Core (#194) | ⚠️ |
| [`document.structure.arrange@1`](docs/structure-arrange.md) | docstruct-arrange (page routing, ids, slides, reading order and facts in one in-process call); no Core consumer yet (acessilia#804) | ✅ |
| [`document.fusion.candidate@1`](docs/fusion-candidate-f1b.md) | docstruct-fusion (bounded mono/dual composition, in-process Docstruct); candidate only, never adopted; no Core consumer yet (acessilia#804) | ✅ |
| `accessibility.mark` | pure-accessibility (in-process) | ✅ |
| `dataset.*` | dataset-github, dataset-huggingface (in-process, optional) | ✅ |
| `artifact.store` / `artifact.retrieve` | minio (primary), filesystem (failover), optional | ✅ |
| `cache.get` / `cache.put` | valkey (optional) | ✅ |

## Key endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/health` | Service status |
| `GET` | `/v1/capabilities` | List capabilities |
| `POST` | `/v1/capabilities/{id}:execute` | Execute a capability |
| `POST` | `/v1/vlm/chat/completions` | OpenAI-compatible chat relay to a VLM provider, under its concurrency limit |
| `GET` | `/v1/providers` | List providers |
| `POST` | `/v1/artifacts` | Store content |
| `GET` | `/v1/artifacts/{id}` | Retrieve content |
| `GET` | `/v1/planning/domain` | PDDL domain fragment |
| `GET` | `/v1/planning/predicates` | PDDL predicates |

> Full API reference: [docs/api.md](docs/api.md)

## CLI

```bash
# List capabilities
acessilia-toolbox capabilities

# List providers and probe their health
acessilia-toolbox providers --health

# Execute a capability
acessilia-toolbox execute document.structure.extract documento.pdf -o resultado.json

# Execute with provenance on stderr
acessilia-toolbox execute document.structure.extract documento.pdf --provenance
```

### Test with sample documents

```bash
# Generate the sample PDFs
python scripts/generate_samples.py

# Extract the report
acessilia-toolbox execute document.structure.extract /tmp/sample-report.pdf \
  -o /tmp/report.json --provenance 2>/tmp/provenance.json

# Inspect the output
python3 -c "
import json
d = json.load(open('/tmp/report.json'))
for e in d['elements']:
    print(f\"  [{e['type']}] {e['text'][:80]}\")
"

# Extract the multi-page document
acessilia-toolbox execute document.structure.extract /tmp/sample-multi-page.pdf \
  -o /tmp/multi.json
python3 -c "
import json
d = json.load(open('/tmp/multi.json'))
print(f\"Pages: {d['summary']['page_count']}, Elements: {d['summary']['element_count']}\")
"

# List capabilities as JSON
acessilia-toolbox capabilities --json | python3 -m json.tool | head -20

# List providers as JSON (credentials redacted)
acessilia-toolbox providers --json | python3 -m json.tool
```

Example output:

```
$ acessilia-toolbox execute document.structure.extract /tmp/sample-report.pdf \
    --provenance 2>/dev/null
document.structure.extract@1 via docling -> /tmp/sample-report.structured-document.json
pages: 1; elements: 7; obligations: 0
```

## Documentation

| Document | What it covers |
|---|---|
| [Architecture](docs/architecture.md) | Boundaries, components, state ownership |
| [Installation](docs/installation.md) | Setup, Docker, config |
| [API](docs/api.md) | REST, MCP, error codes, manual testing |
| [Capability Model](docs/capability-model.md) | Contracts, manifests, interchangeability |
| [PDDL Integration](docs/pddl.md) | Planning semantics |
| [Testing](docs/testing.md) | Test layers, snapshot validation |
| [Production Deployment](docs/production-deployment.md) | Isolated, digest-pinned Toolbox stack and manual promotion |
| [Page Orientation](docs/rapidocr-orient.md) | Optional `image.page.orient` sidecar and auto-rotate preprocessing |
| [PDF/UA Export](docs/pdf-ua-export.md) | `document.export.pdf_ua` sidecar with a pinned Pandoc and TeX Live |
| [DOCX Export](docs/docx-export.md) | `document.export.docx` on the same sidecar, with Pandoc sandboxed |
| [Page rendering](docs/pdf-render.md) | `pdf.render` v2: clip, size bound and raster inputs, PNG by reference |
| [Text spans](docs/text-spans.md) | `document.text.spans`: the text layer with fonts, sizes and baselines |
| [PDF/UA Validation](docs/pdf-ua-validation.md) | `pdf.validate.pdf_ua` sidecar with a pinned veraPDF |
| [TeleOCR Adapter](docs/teleocr.md) | Optional image extraction, configuration and HTTP contract |
| [TeleOCR Evaluation](docs/teleocr-evaluation.md) | Local gains, failure cases, coverage and remaining service validation |
| [Constitution](docs/constitution.md) | Design principles |
| [Contributing](docs/contribution.md) | Workflow, PR checklist |
| [Notebooks](docs/notebooks/) | Interactive provider tour (`docs/notebooks/provider_tour.ipynb`) |

## License

MIT. Provider services retain their own licenses.
