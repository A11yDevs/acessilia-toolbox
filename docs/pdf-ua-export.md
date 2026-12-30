# PDF/UA export

``` text
document.export.pdf_ua : Pandoc JSON AST -> tagged PDF/UA-1 (stored artifact)
```

The `pandoc-pdf-ua` provider calls the `pdf-ua-render` sidecar
(`docker/pdf-ua-render.Dockerfile`), which owns the whole toolchain: Pandoc, a
TeX Live release installed from that year's frozen `tlnet-final` repository,
DejaVu fonts and the `pdf_ua.tex` template. Configure the endpoint with
`PDF_UA_RENDER_URL`. To check the result against PDF/UA, see
[PDF/UA validation](pdf-ua-validation.md).

## Why a sidecar

PDF/UA depends on a fragile combination of the LaTeX kernel, `tagpdf`,
`latex-lab`, `longtable` and Pandoc. A TeX Live updated piecemeal (for example
`tagpdf` newer than the kernel) fails with errors such as
`Undefined control sequence \IfPDFManagementActiveF`. Pinning one image keeps
every consumer on the same, tested toolchain, and keeps several gigabytes of TeX
out of both the Toolbox image and its consumers.

> This page describes version 1, which renders an AST. A call without a version
> reaches [version 2](canonical-render.md), which takes a canonical document and
> refuses an AST, so name `version=1`. Version 1 stays published throughout 0.3.0.

## Request

Send the AST as `application/json`. Images are expected to be already reduced
to text alternatives; the renderer reads nothing but the AST.

``` bash
curl -H "Authorization: Bearer $TOOLBOX_API_KEY" \
  -F file=@document.ast.json\;type=application/json \
  -F version=1 \
  -F 'parameters={"lang":"pt-BR"}' \
  http://localhost:8002/v1/capabilities/document.export.pdf_ua:execute
```

| Parameter | Default | Meaning |
|---|---|---|
| `lang` | `pt-BR` | BCP 47 tag written to the PDF document metadata |

Raw TeX nodes (`RawBlock`/`RawInline` in `latex`, `tex` or `context`) are
rejected anywhere in the AST, metadata included: the sidecar answers `422`,
which the API reports as `400`. Every string therefore reaches LaTeX escaped
by Pandoc, except the formula alternate text below, which the sidecar's own
filter writes after replacing every TeX special character with a space. Shell escape
is off and TeX may only write below its working directory.

### Formula alternate text

Each formula becomes a `Formula` structure element whose `/Alt` is what a
screen reader announces. By default `latex-lab` fills it with the LaTeX source
(`LaTeX formula starts \begin {math} \frac {…} … LaTeX formula ends`). To give
a formula its spoken form, wrap the `Math` in a span with the class
`accessilia-formula` and the text in an `alt` attribute:

``` json
{"t": "Span", "c": [["", ["accessilia-formula"], [["alt", "a fração com numerador s de 4 menos s de 2 …"]]],
                    [{"t": "Math", "c": [{"t": "DisplayMath"}, "\\frac{s(4)-s(2)}{4-2}"]}]]}
```

`filters/formula_alt.lua` turns the span into a TeX group that calls
`\AccessiliaFormulaAlt{…}` (defined in `pdf_ua.tex`) before the formula, so
only that formula's `/Alt` changes. The filter first replaces each of
`\ { } $ & # ^ _ % ~` in the text with a space and collapses the spaces
(`a}b` reads `a b`), so the text can neither inject commands nor unbalance the
group. The group also calls `\AccessiliaFormulaCollect`, which turns
`latex-lab`'s math collection back on: table alignment can switch it off while
it builds a cell, and a formula in a table cell would otherwise get no
`Formula` element. A span with an empty `alt` keeps that element with the
default `/Alt`; a span without the class renders its content as before, and
other writers (`document.export.docx`) ignore the span.

### Quotes and dashes

The text is printed as received. Pandoc writes with `latex-smart` and the fonts have no TeX
ligatures, so `"a"`, `'b'`, a backtick, `<<` and `--` stay as they are, in code and in prose,
and `“a”` and `–` stay typographic. With the ligatures, `"a"` became `”a”`.

### Math font

Formulas are set with `unicode-math` in TeX Gyre DejaVu Math, the OpenType
math font that matches the DejaVu Sans text. Each symbol is written with its
own code point, so the text layer (copy and paste, search, a reader that falls
back from `/Alt`) reads `≠` for `\neq`, not `=` followed by a detached U+0338.
`amsmath` provides the environments (`aligned`); `amssymb` is not loaded,
since it conflicts with `unicode-math`.

Recognizers write the `amssymb` names, so the template keeps all of them
working. `unicode-math` defines most, and `pdf_ua.tex` maps the rest
(`\lozenge`, `\varpropto`, …) to their Unicode-named equivalents: one
undefined command fails the render. The negations Unicode has no single
character for (`\nleqq`, `\nleqslant`, `\nsubseteqq`, …) map to the closest
one it has, so the text layer reads `≰` for `\nleqq`, not `≦` negated; the
`/Alt` is unaffected. The symbols TeX Gyre DejaVu Math has no glyph for
(`\bigstar`, `\subseteqq`, `\pitchfork`, …) fall back to STIX Two Math
instead of rendering as nothing.

### Title

The title of a document often comes from its first heading, and a reader would hear it
twice. `filters/repeated_title.lua` compares them, and leaves out the title above the body
only when all of this holds:

- the first thing the body prints is a heading, and no metadata is printed between it and the
  title (subtitle, author, date, abstract and the like);
- both are plain text: a formula, a note, a link, a subscript or any formatting keeps the
  title, since its text alone does not carry its meaning;
- the texts are equal, but for letter case and for the number and kind of spaces, no-break
  spaces included. An accented letter written as one character and as two counts as a
  difference.

In doubt the title is printed: twice is better than lost. The heading always stays, for
navigation by headings, and the title stays in the PDF's metadata. `document.export.docx`
does the same, with `templates/docx.openxml`, Pandoc's own template with that condition.
`title_check.py` checks these cases in the image build, and that the template still matches
the installed Pandoc.

### Heading numbers

Headings render unnumbered: the rebuilt document already carries its own
numbering in the heading text, so `pdf_ua.tex` sets `secnumdepth` to
`-\maxdimen` as Pandoc's default template does. A document that wants LaTeX
to number its sections can opt in through the AST metadata, with
`numbersections` set to `true` and, optionally, `secnumdepth` (default `5`):

``` json
{"meta": {"numbersections": {"t": "MetaBool", "c": true}}, …}
```

### Table captions

A table's caption is printed above it as written. The template adds no LaTeX label, because
the text already carries the document's number: "Tabela 1 - Chuva" would otherwise read
"Table 1: Tabela 1 - Chuva". Pandoc prints the caption's blocks, not its short form.

**The renderer never numbers a table.** This holds for every caller, in versions 1 and 2: a
caption without a number ("Limites") is printed without one, as in DOCX, TXT and HTML. A
caller that wants a number writes it in the caption. Until 0.3.0, LaTeX added one.

In the structure tree the caption is a `Caption` element, the first child of its `Table`,
before the header row. LaTeX's longtable sets it as a row of the table, which is tagged as a
column header; veraPDF accepts that file, so the image's smoke check reads the structure tree
and looks for each caption's text in the `Caption` of its table.

## LaTeX internals the template uses

`pdf_ua.tex` depends on names that LaTeX does not document as an interface. Changing
`TEXLIVE_YEAR` means checking them; the build's smoke check fails when one stops working.

| Name | Package | Use |
|---|---|---|
| `\@xverbatim` | LaTeX | Redefined: finds the code tokens that do not fit on a row |
| `\LT@c@ption` | longtable | Redefined: sets the caption between rows |
| `tbl/longtable/finalize` socket | latex-lab | Runs with the caption out of the table's children |
| `\g__tbl_struct_table_tl`, `g__tag_struct_kids_…_seq` | latex-lab, tagpdf | The children of the table's element |
| `\MathCollectTrue`, `\l__math_content_template_tl` | latex-lab | A formula's element and alternate text |

### Long code lines

A code line wider than the page breaks at a space and continues on the next line, indented
by 2 em; its own indentation, repeated spaces and blank lines stay. A tab is set as four
spaces, whatever its column. LaTeX would let it run past the page
edge, where it is cut.

A token that does not fit on a row, a long URL for one, breaks between any two characters. No
character is added: a small corner drawn at the end of the row shows that the token goes on,
and it is an artifact, outside the structure. The token is a `Span` with its whole text as
`/ActualText`, for screen readers. A viewer that ignores `/ActualText` still puts a line end
in the token when it is copied. Inline code in prose is not covered: a long token there
passes the margin, as any long word does.

## Response

The PDF is never inlined. The executor stores it in the artifact store and the
result carries a reference (schema `artifact/pdf-export@1`):

``` json
{
  "document": {
    "artifact_id": "sha256:…",
    "media_type": "application/pdf",
    "size_bytes": 101575,
    "pdf_standard": "ua-1",
    "engine": "lualatex",
    "toolchain": {"pandoc": "3.9.0.2", "latex_kernel": "2025-11-01 pl0", "template_sha256": "…"}
  },
  "artifacts": [{"media_type": "application/json"}, {"media_type": "application/pdf"}]
}
```

Download it with `GET /v1/artifacts/{artifact_id}`. The id is the SHA-256 of the
bytes, so a consumer that already holds that id can skip the download.

## Cache

The capability is cacheable. The key covers the AST, `lang` and everything the
sidecar reports on `/version` that shapes a PDF: its own version, Pandoc, engine, LaTeX
kernel, and the digests of the template and of the two filters. A sidecar before 1.2.0
does not report the title filter. Rendering the same document again
returns the stored PDF without running LaTeX; upgrading any component produces a new key. Valkey holds only the small
JSON result, never the PDF.

A cache hit is served only while the stored PDF still exists. If the object was
removed from MinIO, the Toolbox renders again instead of returning an id that
cannot be downloaded. This capability therefore requires an artifact store.

## Build

CI publishes the image as `ghcr.io/a11ydevs/acessilia-toolbox-pdf-ua-render`
(see [installation](installation.md#sidecar-images)). To build it locally:

``` bash
docker build -f docker/pdf-ua-render.Dockerfile -t pdf-ua-render:latest .
```

The build renders a smoke-test PDF, so a broken toolchain fails the build rather
than the first request. CI also validates the smoke-test PDFs against PDF/UA-1
with veraPDF. Override `TEXLIVE_YEAR` or `PANDOC_VERSION` with
`--build-arg` to upgrade deliberately. `PDF_UA_ENGINE` selects `lualatex`
(default, the engine the LaTeX team recommends for tagging) or `xelatex`.
