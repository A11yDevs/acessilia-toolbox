# Acessilia Toolbox Documentation

Acessilia Toolbox is a stateless capability gateway for deterministic
tools used by Acessilia agents. It generalizes the dependency-isolation
approach of the former Structure Extractor into a provider-neutral
toolbox.

## Documentation map

| Document                                             | Purpose                                                             |
|------------------------------------------------------|---------------------------------------------------------------------|
| [architecture.md](architecture.md)                   | System boundaries, components, state ownership, and execution model |
| [architecture.pt-br.md](architecture.pt-br.md)       | System architecture (Brazilian Portuguese)                           |
| [constitution.md](constitution.md)                   | Non-negotiable architectural principles                             |
| [capability-model.md](capability-model.md)           | Normalized capability and provider contracts                        |
| [pddl.md](pddl.md)                                   | PDDL publication and consumption model                              |
| [api.md](api.md)                                     | REST and MCP interface principles                                   |
| [output-validation.md](output-validation.md)         | Provider output contracts, observe/enforce rollout and safe counters |
| [operation-identity.md](operation-identity.md)       | Request binding, retry joining and preparation failures             |
| [operation-identity.pt-br.md](operation-identity.pt-br.md) | Operation request identity (Brazilian Portuguese)              |
| [operation-budget-measurements.md](operation-budget-measurements.md) | Local retention, waiter and retry preparation measurements |
| [s3-failure-policy.md](s3-failure-policy.md) | S3 error classification, safe diagnostics and store/consumer recovery boundaries |
| [artifacts.md](artifacts.md)                         | Artifact references, object storage, hashing, and cache             |
| [tools.md](tools.md)                                 | Candidate capabilities and providers                                |
| [rapidocr-orient.md](rapidocr-orient.md)             | Page orientation provider (English)                                 |
| [rapidocr-orient.pt-br.md](rapidocr-orient.pt-br.md) | Page orientation provider (Brazilian Portuguese)                    |
| [rapidocr-orient.md](rapidocr-orient.md)             | Optional page orientation sidecar and auto-rotate preprocessing     |
| [pdf-ua-export.md](pdf-ua-export.md)                 | PDF/UA export sidecar, pinned toolchain and artifact output         |
| [docx-export.md](docx-export.md)                     | DOCX export on the same sidecar (English)                           |
| [canonical-render.md](canonical-render.md)           | DOCX and PDF/UA from a canonical document: `document.export.docx@2`, `document.export.pdf_ua@2` |
| [canonical-export.md](canonical-export.md)           | Canonical validation and TXT/HTML export: `document.export.canonical@1` |
| [docx-export.pt-br.md](docx-export.pt-br.md)         | DOCX export on the same sidecar (Brazilian Portuguese)              |
| [pdf-ua-validation.md](pdf-ua-validation.md)         | PDF/UA validation sidecar (veraPDF) and its report                  |
| [installation.md](installation.md)                   | Development and deployment guidance                                 |
| [testing.md](testing.md)                             | Testing strategy                                                    |
| [media-inspect.md](media-inspect.md)                 | Deterministic media triage before heavy extraction                  |
| [pdf-render.md](pdf-render.md)                       | Page rendering: `pdf.render` v1 and v2 (clip, size bound, raster inputs) |
| [text-spans.md](text-spans.md)                       | Text layer with fonts and geometry: `document.text.spans`           |
| [text-normalization.md](text-normalization.md)       | Bounded one-pass text normalization: `document.text.normalize@1`    |
| [text-normalization.pt-br.md](text-normalization.pt-br.md) | Text normalization contract (Brazilian Portuguese)             |
| [unicode-repair.md](unicode-repair.md)               | Bounded Unicode repair and negation-overlay reattachment: `document.text.repair_unicode@1` |
| [structure-repair.md](structure-repair.md)           | Bounded structural detection and repair operations: `document.structure.repair@1` |
| [structure-arrange.md](structure-arrange.md)         | Initial structure in one call, with page routing, ids, slides, reading order and facts: `document.structure.arrange@1` |
| [canonical-prepare.md](canonical-prepare.md)         | Pages and canonical document in one call, with what each formula still lacks: `document.canonical.prepare@1` |
| [visual-context.md](visual-context.md) | Visual text ownership and description deduplication: `document.visual.context@1` |
| [table-normalize.md](table-normalize.md) | Garble assessment, backfill, normalization and reread metrics: `document.table.normalize@1`, and `@2` with the complete span extent and the batch materialized-cell ceiling |
| [text-repetition-guard.md](text-repetition-guard.md) | Bounded one-pass repetition guard: `document.text.guard_repetition@1` (deprecated, #194) |
| [text-repetition-guard.pt-br.md](text-repetition-guard.pt-br.md) | Repetition guard contract (Brazilian Portuguese; deprecated, #194) |
| [fusion-candidate-f1b.md](fusion-candidate-f1b.md) | Mono/dual fusion candidate composition and capability: `document.fusion.candidate@1` |
| [fusion-compare.md](fusion-compare.md) | Dual-source fusion comparison operations: `document.fusion.compare@1` |
| [math-recognition.md](math-recognition.md) | Region math recognition with outcome and provenance: `math.recognize@2` (and the `legitimate_absence` sidecar gap) |
| [inline-math.md](inline-math.md) | Inline math from the PDF text layer: `document.math.mark_inline@1` |
| [callout-normalization.md](callout-normalization.md) | Callout grouping, configuration and characterization (English) |
| [callout-normalization.pt-br.md](callout-normalization.pt-br.md) | Callout normalization (Brazilian Portuguese) |
| [contribution.md](contribution.md)                   | Contribution workflow                                               |
| [uml/architecture.md](uml/architecture.md)           | Architecture diagrams                                               |
| [uml/use_cases.md](uml/use_cases.md)                 | Use cases                                                           |
| [uml/sequence_diagrams.md](uml/sequence_diagrams.md) | Sequence diagrams                                                   |

## Design summary

The Toolbox answers four questions:

1.  **What deterministic capabilities are available?**
2.  **What are their machine-readable contracts and planning
    semantics?**
3.  **How can an authorized caller execute one of them?**
4.  **What is their current technical availability?**

It deliberately does **not** answer:

- What goal should the system pursue?
- Which semantic strategy should be selected?
- Which pipeline should be constructed?
- When should reflection or human review occur?
- What should be remembered about a workflow?

Those responsibilities belong to the Agentic Core.
