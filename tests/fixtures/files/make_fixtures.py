"""Write the project-file fixtures in this folder again.

    python tests/fixtures/files/make_fixtures.py

Not run by the tests: the files it writes are committed. The Office files are made with the
libraries people's programs use (python-docx, python-pptx, openpyxl) and the AES-protected PDF
with pypdf and cryptography, none of which Architect depends on, so run it with a Python that has
them (``pip install python-docx python-pptx openpyxl pypdf cryptography``). Everything else is
written by hand here.
"""

from __future__ import annotations

import datetime
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def pdf(pages: list[str]) -> bytes:
    """A small, valid PDF with one line of Helvetica text per line of each page."""
    objects: list[tuple[int, bytes]] = [(1, b"<< /Type /Catalog /Pages 2 0 R >>")]
    kids: list[str] = []
    body: list[tuple[int, bytes]] = []
    number = 4
    for text in pages:
        ops = ["BT", "/F1 12 Tf", "72 720 Td", "14 TL"]
        for line in text.split("\n"):
            ops.append("(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        kids.append(f"{number} 0 R")
        body.append((number, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {number + 1} 0 R "
                             f"/Resources << /Font << /F1 3 0 R >> >> >>".encode()))
        body.append((number + 1, b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
        number += 2
    objects.append((2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()))
    objects.append((3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    objects.extend(body)
    data = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for num, content in objects:
        offsets[num] = len(data)
        data += f"{num} 0 obj\n".encode() + content + b"\nendobj\n"
    xref = len(data)
    data += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for num in range(1, len(objects) + 1):
        data += f"{offsets[num]:010d} 00000 n \n".encode()
    data += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(data)


REPORT_PAGES = [
    "Offer for the roof\nCompany: Example Roofing Ltd.\nDate: 1 December 2026",
    "Scope of work\nRemove the old tiles and lay new clay tiles.\nThe gutters are replaced as well.",
    "Prices\nInsulation of the roof: 4,200 euros.\nNew tiles: 9,800 euros.\nInvoice number INV-1003.",
]


def write_pdfs() -> None:
    (HERE / "report.pdf").write_bytes(pdf(REPORT_PAGES))
    (HERE / "scan.pdf").write_bytes(pdf(["", "", "", "7"]))  # pages without text: a scanned paper
    from pypdf import PdfReader, PdfWriter

    for name, algorithm, user_password in (("aes_owner_only.pdf", "AES-256", ""),
                                           ("rc4_password.pdf", "RC4-128", "secret")):
        writer = PdfWriter(clone_from=PdfReader(HERE / "report.pdf"))
        writer.encrypt(user_password=user_password, owner_password="owner", algorithm=algorithm)
        with open(HERE / name, "wb") as f:
            writer.write(f)


def write_office() -> None:
    import docx
    import openpyxl
    from pptx import Presentation

    d = docx.Document()
    d.add_heading("Quarterly report", 1)
    d.add_paragraph("Revenue grew by 12 % in the third quarter. Café sales were strong.")
    d.add_heading("Details", 2)
    p = d.add_paragraph("First run. ")
    p.add_run("Second run in bold.").bold = True
    table = d.add_table(rows=2, cols=3)
    for r, row in enumerate([["Region", "Q2", "Q3"], ["North", "100", "112"]]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    d.add_paragraph("Line one\nLine two\twith a tab")
    d.core_properties.author = "Alex"
    d.core_properties.last_modified_by = "Alex"
    d.save(HERE / "report.docx")

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Sales"
    sheet.append(["Region", "Units", "Price", "Date", "OK"])
    sheet.append(["North", 12, 9.5, datetime.date(2026, 12, 1), True])
    sheet.append(["South", 7, 11.25, None, False])
    sheet["A5"] = "=SUM(B2:B3)"
    notes = book.create_sheet("Notes")
    notes["B2"] = "A lonely note | with a pipe"
    book.properties.creator = "Alex"
    book.save(HERE / "book.xlsx")

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Roadmap"
    slide.placeholders[1].text = "Ship projects\nShip web search"
    slide.notes_slide.notes_text_frame.text = "Remember to mention the phone app."
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Questions"
    deck.core_properties.author = "Alex"
    deck.core_properties.last_modified_by = "Alex"
    deck.save(HERE / "deck.pptx")


def write_by_hand() -> None:
    with zipfile.ZipFile(HERE / "book.epub", "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" '
                   'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
                   'full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf",
                   '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
                   '<item id="c1" href="ch%201.xhtml" media-type="application/xhtml+xml"/>'
                   '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
                   '<item id="css" href="s.css" media-type="text/css"/></manifest>'
                   '<spine><itemref idref="c2"/><itemref idref="c1"/></spine></package>')
        z.writestr("OEBPS/ch 1.xhtml",
                   '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title><style>p{color:red}</style>'
                   '</head><body><h1>Chapter one</h1><p>It was a dark &amp; stormy night.</p></body></html>')
        z.writestr("OEBPS/ch2.xhtml",
                   '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Two</title></head><body>'
                   '<h1>Chapter two</h1><p>The second chapter comes first in the spine.</p>'
                   '<script>alert(1)</script></body></html>')
    (HERE / "page.html").write_text(
        '<!doctype html><html><head><title>Test page</title><script>var x="<p>no</p>";</script>'
        "<style>body{}</style></head><body><h2>Heading</h2><p>Hello&nbsp;<b>world</b> &mdash; caf&eacute;.</p>"
        "<ul><li>one</li><li>two</li></ul></body></html>", encoding="utf-8", newline="\n")
    (HERE / "notes.md").write_bytes(
        b"# Notes\n\nShort notes about the house.\n\n## Insulation\n\nThe roof needs 20 cm of mineral wool.\n"
        b"Ask about the price per square metre.\n\n## Garden\n\nPlant two apple trees in spring.\n")
    (HERE / "latin.txt").write_bytes("Grüße aus München – „Zitat“ 5 €".encode("cp1252"))
    (HERE / "utf16.txt").write_bytes("Hello UTF-16 ünïcödé".encode("utf-16"))
    (HERE / "utf16nobom.txt").write_bytes("Plain text saved as UTF-16 little endian without a mark".encode("utf-16-le"))


if __name__ == "__main__":
    write_by_hand()
    write_pdfs()
    write_office()
    print("Wrote the fixtures to", HERE, file=sys.stderr)
