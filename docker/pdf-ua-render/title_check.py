"""Build-time check: the title is printed once, and never lost, with this image's Pandoc.

Each case goes through the filters and the templates of the two routes, as in server.py.
The DOCX is read from its XML: the style of each paragraph, in order, and the title in the
file's properties. For the PDF, the LaTeX source says whether the title is printed
(``\\maketitle``); smoke_check.py reads a finished PDF.

It also compares templates/docx.openxml with the default template of the installed Pandoc:
apart from the condition on the title they must be equal, so a new Pandoc fails the build
until its template is taken.

Usage: ``title_check.py [DIRECTORY]``, the one with ``filters`` and ``templates``.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, NamedTuple

TITLE_PARAGRAPH = """    <w:p>
      <w:pPr>
        <w:pStyle w:val="$title-style-id$" />
      </w:pPr>
      $title$
    </w:p>
"""
CONDITION = f"$if(title-in-body)$\n$else$\n{TITLE_PARAGRAPH}$endif$\n"


def text(value: str) -> dict[str, Any]:
    return {"t": "Str", "c": value}


def words(value: str) -> list[dict[str, Any]]:
    """Inlines as Docstruct writes them: only the ASCII space separates."""
    parts: list[dict[str, Any]] = []
    for word in value.split(" "):
        parts += [{"t": "Space"}, *([text(word)] if word else [])]
    return parts[1:]


def math(latex: str) -> dict[str, Any]:
    return {"t": "Math", "c": [{"t": "InlineMath"}, latex]}


def heading(*inlines: dict[str, Any]) -> dict[str, Any]:
    return {"t": "Header", "c": [1, ["s1", [], []], list(inlines)]}


def meta(*inlines: dict[str, Any]) -> dict[str, Any]:
    return {"t": "MetaInlines", "c": list(inlines)}


ANCHOR = {"t": "Div", "c": [["alias", [], []], []]}
BODY = {"t": "Para", "c": words("Texto do corpo.")}
RAIN = words("Chuva na estação")
NOTE = {"t": "Note", "c": [{"t": "Para", "c": words("Nota indispensável.")}]}
LINK = {"t": "Link", "c": [["", [], []], [text("Portal")], ["https://example.org", ""]]}


class Case(NamedTuple):
    title: dict[str, Any]
    blocks: list[dict[str, Any]]
    #: Whether the title is printed above the body.
    printed: bool
    meta: tuple[tuple[str, dict[str, Any]], ...] = ()
    #: Styles that the DOCX must have between the title and the heading.
    between: tuple[str, ...] = ()


def _beside(name: str, *styles: str) -> Case:
    other = (name, meta(*words("Outro texto")))
    return Case(meta(*RAIN), [heading(*RAIN)], True, (other,), styles)


CASES = {
    "same": Case(meta(*RAIN), [heading(*RAIN), BODY], False),
    "string": Case({"t": "MetaString", "c": "Chuva na estação"}, [heading(*RAIN)], False),
    "case-and-spaces": Case(meta(*words("CHUVA  na ESTAÇÃO")), [heading(*RAIN)], False),
    "no-break-spaces": Case(meta(text("Chuva\u00a0na\u202festação")), [heading(*RAIN)], False),
    "after-an-anchor": Case(meta(*RAIN), [ANCHOR, heading(*RAIN)], False),
    "different": Case(meta(text("Chuva")), [heading(*RAIN)], True),
    "heading-after-text": Case(meta(*RAIN), [BODY, heading(*RAIN)], True),
    "no-heading": Case(meta(*RAIN), [BODY], True),
    "forged-mark": Case(
        meta(text("Chuva")),
        [heading(*RAIN)],
        True,
        (("title-in-body", {"t": "MetaBool", "c": True}),),
    ),
    "math-case": Case(meta(math("x")), [heading(math("X"))], True),
    "subscript": Case(
        meta(text("H"), {"t": "Subscript", "c": [text("2")]}, text("O")),
        [heading(text("H2O"))],
        True,
    ),
    "superscript": Case(
        meta(text("x"), {"t": "Superscript", "c": [text("2")]}), [heading(text("x2"))], True
    ),
    "link": Case(meta(LINK), [heading(text("Portal"))], True),
    "note": Case(meta(text("Portal"), NOTE), [heading(text("Portal"))], True),
    "formula-in-the-heading": Case(meta(text("x")), [heading(math("x"))], True),
    "subtitle": _beside("subtitle", "Subtitle"),
    "author": _beside("author", "Author"),
    "date": _beside("date", "Date"),
    "abstract": _beside("abstract", "AbstractTitle", "Abstract"),
}


def _pandoc(ast: dict[str, Any], *arguments: str) -> bytes:
    return subprocess.run(
        ["pandoc", "--from", "json", "--standalone", *arguments, "-o", "-"],
        input=json.dumps(ast).encode(), check=True, capture_output=True, timeout=60,
    ).stdout


def case_errors(directory: Path, case: Case) -> list[str]:
    ast = {
        "pandoc-api-version": [1, 23, 1],
        "meta": {"title": case.title, **dict(case.meta)},
        "blocks": case.blocks,
    }
    title_filter = f"--lua-filter={directory}/filters/repeated_title.lua"
    docx = zipfile.ZipFile(io.BytesIO(_pandoc(
        ast, "--to", "docx", "--sandbox", f"--template={directory}/templates/docx.openxml",
        title_filter,
    )))
    latex = _pandoc(
        ast, "--to", "latex-smart", f"--template={directory}/templates/pdf_ua.tex",
        f"--lua-filter={directory}/filters/formula_alt.lua", title_filter,
    ).decode()
    styles = re.findall(r'<w:pStyle w:val="(\w+)" />', docx.read("word/document.xml").decode())
    errors = []
    before_body = (["Title"] if case.printed else []) + list(case.between)
    if styles[: len(before_body)] != before_body or styles.count("Title") != case.printed:
        errors.append(f"DOCX paragraphs are {styles}, expected to start with {before_body}")
    if styles.count("Heading1") != sum(block["t"] == "Header" for block in case.blocks):
        errors.append(f"DOCX lost a heading: {styles}")
    if not re.search(r"<dc:title>[^<]", docx.read("docProps/core.xml").decode()):
        errors.append("DOCX lost the title in its properties")
    if ("\\maketitle" in latex.split("\\begin{document}")[1]) is not case.printed:
        errors.append(f"PDF: title printed is not {case.printed}")
    if "pdftitle={}" in latex or "pdftitle={" not in latex:
        errors.append("PDF lost the title in its metadata")
    return errors


def template_errors(directory: Path) -> list[str]:
    """Where templates/docx.openxml is not the installed default plus the condition."""
    default = subprocess.run(
        ["pandoc", "--print-default-template=openxml"], check=True, capture_output=True, timeout=60
    ).stdout.decode()
    ours = (directory / "templates" / "docx.openxml").read_text(encoding="utf-8")
    ours = re.sub(r"^\$--.*\n", "", ours, flags=re.M)
    if ours.count(CONDITION) != 1 or ours.replace(CONDITION, TITLE_PARAGRAPH) != default:
        return ["templates/docx.openxml is not this Pandoc's default plus the title condition"]
    return []


def main(directory: Path) -> int:
    errors = template_errors(directory)
    for name, case in CASES.items():
        errors += [f"{name}: {error}" for error in case_errors(directory, case)]
    print("\n".join(errors) or f"title: {len(CASES)} cases as expected in DOCX and PDF")
    return bool(errors)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent))
