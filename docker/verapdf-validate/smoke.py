"""Build-time smoke test: validate an untagged PDF through the server's own code.

The PDF has no structure tree, so veraPDF must report it as not compliant with
PDF/UA-1. Passing proves the JRE, veraPDF, its JSON report and the
normalization all work together.

Also exercises the Acessilia PDF/UA-1 supplement (#124) on its own pair of
minimal tagged PDFs: ``Ordered`` (a PDF 2.0 ``ListNumbering`` value) must fail
it, ``Decimal`` (PDF 1.7) must pass, and the ``ua2`` profile must report it as
not applicable rather than omitting the section.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import server


def minimal_pdf() -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def tagged_list_pdf(list_numbering: str) -> bytes:
    """A minimally tagged PDF with one ``L`` structure element.

    Just enough structure for veraPDF's object model to expose one ``SEL``
    (structure element) object: a ``StructTreeRoot``, one ``Document``
    element, one ``L`` element carrying the attribute under test, and a
    ``ParentTree`` entry linking it to a single empty marked-content span on
    the page. Nothing else is tagged, so only the supplement's own rule is
    ever exercised by this fixture.
    """
    content = b"/L << /MCID 0 >> BDC EMC"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /StructTreeRoot 4 0 R /MarkInfo << /Marked true >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> "
        b"/Contents 8 0 R /StructParents 0 >>",
        b"<< /Type /StructTreeRoot /K 5 0 R /ParentTree 7 0 R /ParentTreeNextKey 1 >>",
        b"<< /Type /StructElem /S /Document /P 4 0 R /K [6 0 R] >>",
        (
            "<< /Type /StructElem /S /L /P 5 0 R /Pg 3 0 R /K 0 "
            f"/A << /O /List /ListNumbering /{list_numbering} >> >>"
        ).encode("ascii"),
        b"<< /Nums [0 [6 0 R]] >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _check_supplement(list_numbering: str, *, expect_failure: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "document.pdf"
        pdf.write_bytes(tagged_list_pdf(list_numbering))
        report = server.run_verapdf(pdf, "ua1")
    supplement = report["supplement"]
    assert supplement["applicable"] is True, supplement
    assert supplement["ran"] is True, supplement
    assert supplement["error"] is None, supplement
    assert bool(supplement["failures"]) is expect_failure, supplement
    assert (supplement["summary"]["failed_rules"] > 0) is expect_failure, supplement


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "document.pdf"
        pdf.write_bytes(minimal_pdf())
        report = server.run_verapdf(pdf, "ua1")
    assert report["compliant"] is False, report
    assert report["failures"], report
    assert server.toolchain()["verapdf"], "veraPDF did not report its version"
    print(f"veraPDF {server.toolchain()['verapdf']}: {report['statement']}")

    _check_supplement("Ordered", expect_failure=True)
    _check_supplement("Decimal", expect_failure=False)

    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "document.pdf"
        pdf.write_bytes(tagged_list_pdf("Decimal"))
        ua2_report = server.run_verapdf(pdf, "ua2")
    assert ua2_report["supplement"] == {
        "name": server.SUPPLEMENT_NAME,
        "hash": server.supplement_hash(),
        "applicable": False,
        "ran": False,
        "error": None,
        "summary": None,
        "failures": [],
    }, ua2_report["supplement"]
    print("Acessilia PDF/UA-1 supplement: Ordered fails, Decimal passes, ua2 not applicable")


if __name__ == "__main__":
    main()
