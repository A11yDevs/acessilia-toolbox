"""Build-time check: the smoke PDF carries the formula's alternate text and math text layer.

smoke.json marks its first formula with an ``accessilia-formula`` span; the
image only builds if filters/formula_alt.lua and \\AccessiliaFormulaAlt in
pdf_ua.tex turned it into /Alt on a Formula reachable in the structure tree. A
latex-lab update that renames the alt template would otherwise silently bring
back "LaTeX formula starts ...".
Extra arguments are the alts another smoke file expects instead, each on a
Formula element: table-smoke.json has formulas in a header and a data cell,
where table alignment can switch math collection off and drop the Formula.

The same formula has ``\\neq``. Set in TeX Gyre DejaVu Math by unicode-math, its
glyph maps to U+2260 in the font's ToUnicode CMap; with the legacy math fonts
it is ``\\not`` over "=" and the text layer reads "=" plus an orphan U+0338.
tagpdf's ``uncompress`` leaves the CMaps readable as plain text.

Math letters reach the text layer as base letters: the template maps unicode-math's
italic and bold italic Mathematical Alphanumeric Symbols (``v`` is U+1D463) back
to ``v``, which readers ignoring the Formula /Alt would otherwise announce as a
symbol. With ``--require-double-struck`` (the default smoke, whose formula has
``\\mathbb{R}``), U+211D must also be there: a double-struck letter means
something else than its base letter.

With ``--require-lists`` (the default smoke, which has an ordered and a bullet
list), the file must tag its lists, and every ``ListNumbering`` must be a PDF 1.7
value: latex-lab writes the PDF 2.0 ones unless the template redeclares them.

The raw Poppler extraction must have no hyphenated word at a line end and no
non-whitespace C0 control characters. Requires ``pdftotext``; extraction errors
fail the build rather than skipping the guard.

With ``--caption=TEXT``, once for each captioned table (table-smoke.json), the raw
text must have TEXT as a whole line, once: the caption is printed, without a number
that LaTeX added to it. In the structure tree, read by Poppler, TEXT must be in the
only Caption of its Table, which is the first child and comes before the header row.
veraPDF does not report a caption tagged as a header cell.

With ``--require-quotes`` (the default smoke), the raw text must have the smoke's line of
quotes and dashes as received, not as TeX ligatures.

With ``--code=JSON`` (the default smoke), each code block of that Pandoc AST must be on
the page as written, read from the position of its words: every word, the indentation, the
repeated spaces, a tab as four spaces and the blank lines. Only a line wider than the page
may break, at a single space or, for a token wider than the page, inside the token, whose
whole text must then be an /ActualText. Each block must fit on one page.

With ``--line=TEXT`` (table-smoke.json), the raw text must have TEXT as a whole line, once:
its title is also its first heading, and only the heading is printed.

Usage: ``smoke_check.py PDF [--require-double-struck] [--require-lists] [--caption=TEXT ...]
[--require-quotes] [--code=JSON] [--line=TEXT ...] [EXPECTED_ALT ...]``.
"""

import html
import json
import re
import subprocess
import sys
import zlib
from collections.abc import Collection
from contextlib import suppress
from itertools import pairwise
from pathlib import Path

EXPECTED = "conjunto dos h reais com h maior ou igual a menos 2 e h diferente de 0"
MATH_FONT = b"TeXGyreDejaVuMath"
NOT_EQUAL, COMBINING_NOT = "\u2260", "\u0338"
DOUBLE_STRUCK_R = "\u211d"
#: The line of the default smoke that TeX ligatures would change.
QUOTES = "reto \"a\" 'b' `c` <<d>> ,,e -- f; curvo \u201cg\u201d \u2018h\u2019 \u2013 i"
#: What the template sets for a tab in code.
TAB_SPACES = 4
#: ListNumbering values of PDF 1.7 (ISO 32000-1, 14.8.5.5), the base of PDF/UA-1.
#: Ordered, Unordered and Description exist only in PDF 2.0.
PDF17_LIST_NUMBERING = frozenset(
    {"None", "Disc", "Circle", "Square", "Decimal", "UpperRoman", "LowerRoman",
     "UpperAlpha", "LowerAlpha"}
)


_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}


def _decode(raw: bytes) -> str:
    # "utf-16" honours the byte order mark of either endianness.
    return raw.decode("utf-16") if raw[:2] in (b"\xfe\xff", b"\xff\xfe") else raw.decode("latin-1")


def _literal(pdf: bytes, start: int) -> bytes:
    """A PDF literal string from just after its "(": balanced parentheses, escapes, EOLs."""
    out, depth, i = bytearray(), 1, start
    while i < len(pdf):
        char = pdf[i : i + 1]
        if char == b"\\":
            following = pdf[i + 1 : i + 2]
            octal = re.match(rb"[0-7]{1,3}", pdf[i + 1 : i + 4])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += 1 + len(octal.group(0))
                continue
            if following in (b"\r", b"\n"):
                # A backslash before an end of line continues the line (PDF 7.3.4.2).
                i += 3 if pdf[i + 1 : i + 3] == b"\r\n" else 2
                continue
            out += _ESCAPES.get(following, following)
            i += 2
            continue
        if char == b"(":
            depth += 1
        elif char == b")":
            depth -= 1
            if depth == 0:
                break
        elif char == b"\r":
            # Any unescaped end of line reads as a single LF (PDF 7.3.4.2).
            char = b"\n"
            if pdf[i + 1 : i + 2] == b"\n":
                i += 1
        out += char
        i += 1
    return bytes(out)


def alternate_texts(pdf: bytes, key: bytes = b"Alt") -> list[str]:
    """Every /Alt of the file, or another text key, written as a hex or as a literal string."""
    texts = []
    for match in re.finditer(rb"/" + key + rb"\s*(?:<([0-9A-Fa-f\s]*)>|\()", pdf):
        if match.group(1) is not None:
            digits = re.sub(rb"\s", b"", match.group(1)).decode()
            # An odd number of digits ends with an implicit 0 (PDF 7.3.4.3).
            texts.append(_decode(bytes.fromhex(digits + "0" * (len(digits) % 2))))
        else:
            texts.append(_decode(_literal(pdf, match.end())))
    return texts


def _element_texts(
    pdf: bytes,
    element: bytes,
    key: bytes,
    reachable_ids: list[str] | None = None,
) -> list[str]:
    """Text values on structure elements, optionally ordered by reachable IDs.

    tagpdf's ``uncompress`` writes each StructElem as a plain object; the key
    on any other element (a figure, a paragraph) does not count. Passing IDs
    from ``pdfinfo -struct-text`` excludes orphan elements left by latex-lab.
    An ID shared by two physical elements cannot identify the reachable one.
    """
    by_id: dict[str, str] = {}
    all_texts: list[str] = []
    reachable = set(reachable_ids) if reachable_ids is not None else set()
    for obj in re.finditer(rb"\d+\s+\d+\s+obj(.*?)endobj", pdf, re.S):
        body = obj.group(1)
        if re.search(rb"/Type\s*/StructElem\b", body) and re.search(
            rb"/S\s*/" + element + rb"\b", body
        ):
            texts = alternate_texts(body, key) or [""]
            all_texts.extend(texts)
            identifiers = alternate_texts(body, b"ID") if reachable_ids is not None else []
            if identifiers:
                element_id = identifiers[0]
                if element_id in reachable:
                    if element_id in by_id:
                        raise ValueError(f"ambiguous physical {element.decode()} ID: {element_id}")
                    by_id[element_id] = texts[0]
    if reachable_ids is None:
        return all_texts
    return [by_id.get(identifier, "") for identifier in reachable_ids]


def formula_alternate_texts(
    pdf: bytes, reachable_ids: list[str] | None = None
) -> list[str]:
    """The /Alt of each Formula, optionally restricted to reachable IDs."""
    return _element_texts(pdf, b"Formula", b"Alt", reachable_ids)


def span_actual_texts(pdf: bytes) -> list[str]:
    """The /ActualText of each Span structure element, "" for one without it."""
    return _element_texts(pdf, b"Span", b"ActualText")


def structure_element_ids(outline: str, kind: str) -> list[str]:
    """Unique IDs of reachable ``kind`` elements in Poppler's structure outline."""
    kind_pattern = re.compile(rf"^\s*{re.escape(kind)}(?:[\s:]|$)")
    id_pattern = re.compile(rf"^\s*{re.escape(kind)}\s+<([^>]+)>")
    identifiers = []
    for line in outline.splitlines():
        if not kind_pattern.match(line):
            continue
        match = id_pattern.match(line)
        if match is None:
            raise ValueError(f"reachable {kind} element has no structure ID: {line.strip()}")
        identifiers.append(match.group(1))
    if len(identifiers) != len(set(identifiers)):
        raise ValueError(f"duplicate IDs for reachable {kind} elements: {identifiers}")
    return identifiers


def _hex_text(digits: bytes) -> str | None:
    """The UTF-16BE text of a CMap target, or None for a malformed one.

    An odd number of digits, a lone surrogate or a range that carries its last
    code unit past FFFF has no text; skipping it keeps the check's own message.
    """
    try:
        return bytes.fromhex(digits.decode()).decode("utf-16-be")
    except ValueError:
        return None


def text_layer(pdf: bytes) -> set[str]:
    """Every text a glyph maps to in the file's uncompressed ToUnicode CMaps."""
    texts = set()
    for cmap in re.finditer(rb"begincmap(.*?)endcmap", pdf, re.S):
        body = cmap.group(1)
        for block in re.finditer(rb"beginbfchar(.*?)endbfchar", body, re.S):
            for _, target in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block.group(1)):
                texts.add(_hex_text(target))
        for block in re.finditer(rb"beginbfrange(.*?)endbfrange", body, re.S):
            ranges = re.findall(
                rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])",
                block.group(1),
            )
            for low, high, target in ranges:
                if target.startswith(b"["):
                    texts.update(
                        _hex_text(item) for item in re.findall(rb"<([0-9A-Fa-f]+)>", target)
                    )
                    continue
                # A range target increments its last code unit (PDF 9.10.3).
                first = target[1:-1]
                for offset in range(int(high, 16) - int(low, 16) + 1):
                    unit = int(first[-4:], 16) + offset
                    texts.add(_hex_text(first[:-4] + b"%04X" % unit))
    texts.discard(None)
    return texts


def math_italic_letters(texts: set[str]) -> set[str]:
    """The italic and bold italic math letters left in a text layer.

    Latin U+1D434-U+1D49B, the italic h U+210E, dotless i and j U+1D6A4-U+1D6A5
    and Greek U+1D6E2-U+1D755: the styles the template maps to base letters.
    The layer holds every font's CMap, so a U+210E typed in the prose (which the
    template keeps) counts too: a smoke checked with this has none.
    """
    return {
        char
        for text in texts
        for char in text
        if 0x1D434 <= ord(char) <= 0x1D49B
        or ord(char) in (0x210E, 0x1D6A4, 0x1D6A5)
        or 0x1D6E2 <= ord(char) <= 0x1D755
    }


def list_numbering_values(pdf: bytes) -> list[str]:
    """Every /ListNumbering value of the file, in its objects or its Flate streams.

    Only direct name operands (``/ListNumbering/Decimal``) are read. An indirect
    reference (``/ListNumbering 12 0 R``) or a stream this check cannot inflate
    (for example a Flate stream with a predictor) is not seen; the
    ``--require-lists`` check still fails the build when the attribute is
    missing entirely.
    """
    blobs = [pdf]
    for stream in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf, re.S):
        with suppress(zlib.error):
            blobs.append(zlib.decompress(stream.group(1)))
    return [
        value.decode()
        for blob in blobs
        for value in re.findall(rb"/ListNumbering\s*/([A-Za-z]+)", blob)
    ]


def list_numbering_errors(numbering: list[str], *, require_lists: bool) -> list[str]:
    """PDF/UA-1 list-numbering errors; empty when every value is valid.

    ``numbering`` is the output of :func:`list_numbering_values`. With
    ``require_lists`` (the default smoke) finding no numbering at all is also an
    error: latex-lab stopped tagging the list, so the check would otherwise pass
    on a file that no longer exercises the rule.
    """
    errors = []
    if invalid := sorted(set(numbering) - PDF17_LIST_NUMBERING):
        errors.append(f"ListNumbering values outside PDF 1.7 (PDF/UA-1): {invalid}")
    if require_lists and not numbering:
        errors.append("no ListNumbering in a smoke that has lists: latex-lab stopped tagging them")
    return errors


def text_extraction_errors(text: str) -> list[str]:
    """Reject split words and non-whitespace C0 controls in Poppler's raw text.

    Raw order matters: normal pdftotext joins hyphenated halves and hides the
    regression. Form feeds are page separators, not document control defects.
    """
    errors = []
    hyphenated = [
        index for index, line in enumerate(text.splitlines(), start=1)
        if re.search(r"[^\W\d_][-\u00ad]$", line.rstrip())
    ]
    if hyphenated:
        errors.append(f"hyphenated word at raw line end: {hyphenated}")
    controls = sorted({ord(char) for char in text if ord(char) < 32 and char not in "\t\n\v\f\r"})
    if controls:
        errors.append("non-whitespace control characters in text layer: " +
                      ", ".join(f"U+{code:04X}" for code in controls))
    return errors


def line_errors(text: str, wanted: list[str]) -> list[str]:
    """Each wanted text that is not exactly one whole line of the raw text."""
    lines = [line.strip() for line in text.splitlines()]
    return [
        f"not exactly one line of its own: {each!r}"
        for each in wanted
        if lines.count(each) != 1
    ]


def page_words(path: Path) -> list[tuple[str, float, float, float]]:
    """Each word of the PDF, with its left, right and top positions, row by row.

    Poppler takes code with wide gaps for columns and orders it by column, so the order
    comes from the positions."""
    result = subprocess.run(
        ["pdftotext", "-bbox", "-enc", "UTF-8", str(path), "-"],
        check=True, capture_output=True, timeout=60,
    )
    words = []
    for page in result.stdout.decode("utf-8").split("<page ")[1:]:
        found = re.findall(
            r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="[\d.]+">(.*?)</word>',
            page,
        )
        words += sorted(
            ((html.unescape(text), float(left), float(right), float(top))
             for left, top, right, text in found),
            key=lambda word: (word[3], word[1]),
        )
    return words


def _token_pieces(
    words: list[str], tokens: list[tuple[str, int, int]]
) -> list[tuple[str, int, int, str]] | None:
    """The tokens as the page has them from its first word on, or None for other words.

    A token in more than one word gives one piece for each. Each piece has its text, its
    line, its column and, after the first of a token, the whole token."""
    pieces: list[tuple[str, int, int, str]] = []
    at = 0
    for token, line, column in tokens:
        read = ""
        while read != token:
            if at == len(words) or not words[at] or not token.startswith(read + words[at]):
                return None
            pieces.append((words[at], line, column + len(read), token if read else ""))
            read += words[at]
            at += 1
    return pieces


def code_errors(
    words: list[tuple[str, float, float, float]],
    codes: list[str],
    whole_tokens: Collection[str] = (),
) -> list[str]:
    """Where the page does not show the code blocks, each after the one before it.

    ``whole_tokens`` are the /ActualText values of the file's Spans: a token that breaks
    must be there.
    Columns count from the text's margin, so something in the document must start there."""
    margin = min((left for _, left, _, _ in words), default=0.0)
    errors = []
    start = 0
    for code in codes:
        found, start = _code_block_errors(words, start, margin, code, whole_tokens)
        errors += found
    return errors


def _code_block_errors(
    words: list[tuple[str, float, float, float]],
    after: int,
    margin: float,
    code: str,
    whole_tokens: Collection[str],
) -> tuple[list[str], int]:
    """The errors of the first block from word ``after`` on, and the word that follows it."""
    lines = code.replace("\t", " " * TAB_SPACES).split("\n")
    tokens = [
        (match.group(), number, match.start())
        for number, line in enumerate(lines)
        for match in re.finditer(r"\S+", line)
    ]
    found = [word[0] for word in words]
    start, expected = next(
        (
            (at, pieces)
            for at in range(after, len(found))
            if (pieces := _token_pieces(found[at:], tokens)) is not None
        ),
        (after, None),
    )
    if expected is None:
        return [f"code words missing, changed or cut: {code!r}"], after
    block = words[start : start + len(expected)]
    text, left, right, top = block[0]
    width = (right - left) / len(text)
    tops = [word[3] for word in block]
    leading = min((b - a for a, b in pairwise(tops) if b - a > 1), default=1.0)
    errors = [
        f"code token breaks without its whole text in /ActualText: {token!r}"
        for token in dict.fromkeys(token for *_, token in expected if token)
        if token not in whole_tokens
    ]
    wraps = 0
    # The columns that the current row is shifted by: zero until a line breaks.
    shift = 0
    row = 0
    for index, ((text, number, column, broken), (_, left, _, y)) in enumerate(
        zip(expected, block, strict=True)
    ):
        at_column = round((left - margin) / width)
        at_row = round((y - top) / leading)
        if index and expected[index - 1][1] == number and at_row == row + 1:
            before = expected[index - 1]
            if not broken and column - before[2] - len(before[0]) != 1:
                errors.append(f"code line {number + 1} breaks at repeated spaces: {text!r}")
            wraps += 1
            shift = column - at_column
        elif not index or expected[index - 1][1] != number:
            shift = 0
        row = at_row
        if at_row != number + wraps:
            errors.append(f"code line {number + 1} is on row {at_row + 1}: {text!r}")
        if at_column + shift != column:
            errors.append(
                f"code line {number + 1}: {text!r} at column {at_column + shift}, not {column}"
            )
    return errors, start + len(expected)


def code_blocks(ast: str) -> list[str]:
    """The text of each top-level code block of a Pandoc JSON AST."""
    return [block["c"][1] for block in json.loads(ast)["blocks"] if block["t"] == "CodeBlock"]


def structure_tables(outline: str) -> list[list[tuple[str, str, set[str]]]]:
    """The tables in ``pdfinfo -struct-text``: for each child, its type, its text and the
    types of its own children. Poppler indents each element under its parent."""
    tables: list[list[tuple[str, str, set[str]]]] = []
    table: int | None = None
    child = 0
    for line in outline.splitlines():
        depth = len(line) - len(line.lstrip())
        text = line.strip()
        element = re.match(r"([A-Z]\w*)\b", text)
        if table is not None and element and depth <= table:
            table = None
        if table is None:
            if element and element.group(1) == "Table":
                table, child = depth, 0
                tables.append([])
        elif element:
            child = child or depth
            if depth == child:
                tables[-1].append((element.group(1), "", set()))
            elif depth == child + (child - table):
                tables[-1][-1][2].add(element.group(1))
        elif text.startswith('"') and tables[-1]:
            kind, before, kinds = tables[-1][-1]
            tables[-1][-1] = (kind, before + text[1:].removesuffix('"'), kinds)
    return tables


def caption_structure_errors(outline: str, captions: list[str]) -> list[str]:
    """The captioned tables must be the expected ones, in order, each with one Caption that
    is its first child, holds the caption's text and is followed by a row of header cells."""
    tables = [t for t in structure_tables(outline) if any(kind == "Caption" for kind, *_ in t)]
    found = [
        " ".join(text.split()) for table in tables for kind, text, _ in table if kind == "Caption"
    ]
    if found != captions:
        return [f"text of the Caption elements: {found}, not {captions}"]
    return [
        f"not a Caption followed by a header row: {caption!r}"
        for caption, table in zip(captions, tables, strict=True)
        if [kind for kind, *_ in table[:2]] != ["Caption", "TR"] or table[1][2] != {"TH"}
    ]


def structure_outline(path: Path) -> str:
    """The structure tree with its text, as Poppler reads it."""
    result = subprocess.run(
        ["pdfinfo", "-struct-text", str(path)], check=True, capture_output=True, timeout=60
    )
    return result.stdout.decode("utf-8", errors="replace")


def raw_text_errors(path: Path, wanted: list[str] | None = None) -> list[str]:
    """Fail closed if the raw extractor is absent, fails or emits invalid UTF-8."""
    result = subprocess.run(
        ["pdftotext", "-raw", "-enc", "UTF-8", str(path), "-"],
        check=True, capture_output=True, timeout=60,
    )
    text = result.stdout.decode("utf-8")
    return text_extraction_errors(text) + line_errors(text, wanted or [])


REQUIRE_DOUBLE_STRUCK = "--require-double-struck"
REQUIRE_LISTS = "--require-lists"
CAPTION = "--caption="
CODE = "--code="
LINE = "--line="
REQUIRE_QUOTES = "--require-quotes"


if __name__ == "__main__":
    pdf_path = Path(sys.argv[1])
    pdf = pdf_path.read_bytes()
    options = sys.argv[2:]
    require_double_struck = REQUIRE_DOUBLE_STRUCK in options
    require_lists = REQUIRE_LISTS in options
    printed = [QUOTES] if REQUIRE_QUOTES in options else []
    printed += [arg.removeprefix(LINE) for arg in options if arg.startswith(LINE)]
    code_files = [arg.removeprefix(CODE) for arg in options if arg.startswith(CODE)]
    captions = [arg.removeprefix(CAPTION) for arg in options if arg.startswith(CAPTION)]
    expected_alts = [
        arg for arg in options
        if arg not in (REQUIRE_DOUBLE_STRUCK, REQUIRE_LISTS, REQUIRE_QUOTES)
        and not arg.startswith((CAPTION, CODE, LINE))
    ]
    outline = structure_outline(pdf_path)
    formula_ids = structure_element_ids(outline, "Formula")
    texts = formula_alternate_texts(pdf, formula_ids)
    for expected in expected_alts or [EXPECTED]:
        if expected not in texts:
            sys.exit(f"formula alternate text missing; Formula /Alt found: {texts}")
    if MATH_FONT not in pdf:
        sys.exit(f"math font {MATH_FONT.decode()} not embedded: unicode-math did not take effect")
    # Document-wide: the U+0338 check reads every font's CMap, text fonts
    # included, so a smoke or alt text with a decomposed combining sequence
    # would trip it too.
    layer = text_layer(pdf)
    if NOT_EQUAL not in layer or any(COMBINING_NOT in text for text in layer):
        sys.exit("\\neq is not U+2260 in the text layer (legacy \\not overlay?)")
    if italic := math_italic_letters(layer):
        sys.exit(f"math letters reach the text layer as symbols: {sorted(italic)}")
    if require_double_struck and DOUBLE_STRUCK_R not in layer:
        sys.exit("\\mathbb{R} lost U+211D in the text layer")
    errors = list_numbering_errors(
        list_numbering_values(pdf), require_lists=require_lists
    )
    errors.extend(raw_text_errors(Path(sys.argv[1]), [*captions, *printed]))
    for code_file in code_files:
        blocks = code_blocks(Path(code_file).read_text(encoding="utf-8"))
        if not blocks:
            errors.append(f"no code block in {code_file}")
        errors.extend(
            code_errors(page_words(Path(sys.argv[1])), blocks, span_actual_texts(pdf))
        )
    if captions:
        errors.extend(caption_structure_errors(outline, captions))
    if errors:
        sys.exit("\n".join(errors))
    print("smoke: formula alternate text present, math text layer has U+2260 and base letters")
