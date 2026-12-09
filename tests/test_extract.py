"""architect.extract: every kind of project file to text, the hostile ones refused, and the child
process that does the reading (killed when it takes too long)."""

from __future__ import annotations

import asyncio
import codecs
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from architect import extract, procutil
from architect.extract import (
    MSG_DAMAGED,
    MSG_KIND,
    MSG_NO_TEXT,
    MSG_ODD_XML,
    MSG_OLD_OFFICE,
    MSG_PASSWORD,
    MSG_PICTURE,
    MSG_PROTECTED_BOOK,
    MSG_PROTECTED_PDF,
    MSG_SCAN,
    MSG_TOO_BIG_INSIDE,
    MSG_TOO_SLOW,
    MSG_VERY_LONG,
    decode_text,
    extract_file,
    kind_of,
    refusal,
)

FIXTURES = Path(__file__).parent / "fixtures" / "files"
ROOT = Path(__file__).resolve().parent.parent
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


@pytest.mark.parametrize("name", ["report.pdf", "scan.pdf", "notes.md", "latin.txt", "page.html"])
def test_fixtures_are_checked_out_byte_for_byte(name):
    """These fixtures hold no NUL byte, so git would treat them as text and a Windows checkout
    would turn their line ends into CR LF (breaking a PDF's offsets): the folder's
    .gitattributes says "-text". They were written with LF line ends only."""
    assert (FIXTURES / ".gitattributes").read_text(encoding="utf-8").splitlines()[-1] == "* -text"
    assert b"\r" not in (FIXTURES / name).read_bytes()


def _read(name: str, kind: str | None = None) -> extract.Extracted:
    path = FIXTURES / name
    return extract_file(path, kind or kind_of(name, path.read_bytes()[:extract.SNIFF_BYTES]))


def _docx(tmp_path: Path, document: bytes, name: str = "x.docx", **extra: bytes) -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", document)
        for member, data in extra.items():
            z.writestr(member.replace("__", "/"), data)
    return path


def _paragraphs(*texts: str) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{t}</w:t></w:r></w:p>" for t in texts)
    return f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'.encode()


# ---------------------------------------------------------------------------
# Which kind of file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "head", "kind"), [
    ("offer.pdf", b"%PDF-1.7\n", "pdf"),
    ("offer.bin", b"%PDF-1.4\n", "pdf"),  # by its bytes, whatever the name says
    ("offer.pdf", b"garbage", "pdf"),  # by its name: reading it will say it is damaged
    ("report.docx", b"PK\x03\x04rest", "docx"),
    ("report.docm", b"PK\x03\x04rest", "docx"),
    ("deck.pptx", b"PK\x03\x04rest", "pptx"),
    ("book.xlsx", b"PK\x03\x04rest", "xlsx"),
    ("book.epub", b"PK\x03\x04rest", "epub"),
    ("book.zip", b"PK\x03\x04\x00\x00mimetypeapplication/epub+zip", "epub"),
    ("archive.zip", b"PK\x03\x04rest", "unknown"),
    ("old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", "oldoffice"),
    ("old.xls", b"anything", "oldoffice"),
    ("secret.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", "docx"),  # a Word file with a password
    ("photo.jpg", b"\xff\xd8\xff\xe0", "picture"),
    ("photo.txt", b"\x89PNG\r\n\x1a\n", "picture"),
    ("photo.heic", b"\x00\x00\x00\x18ftypheic", "picture"),
    ("image.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", "picture"),
    ("drawing.svg", b"<svg></svg>", "picture"),
    ("notes.md", b"# Notes\n\nText", "text"),
    ("data.csv", b"a,b\n1,2\n", "text"),
    ("program.py", b"print('hello')\n", "text"),
    ("no-extension", b"Plain words.\n", "text"),
    ("page.htm", b"<p>Hello</p>", "html"),
    ("saved.txt", b"<!-- saved -->\n<!DOCTYPE html><html><body>x</body></html>", "html"),
    ("letter.rtf", b"{\\rtf1\\ansi Hello}", "unknown"),
    ("letter.txt", b"{\\rtf1\\ansi Hello}", "unknown"),
    ("sheet.ods", b"PK\x03\x04", "unknown"),
    ("program.exe", b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff", "unknown"),
    ("utf16.txt", "Hello".encode("utf-16-le"), "text"),
    ("random.dat", bytes(range(256)) * 4, "unknown"),
    ("empty.txt", b"", "text"),
])
def test_kind_of(name, head, kind):
    assert kind_of(name, head) == kind


def test_refusals_have_their_sentences():
    assert refusal("picture") == MSG_PICTURE == "Pictures can't be project files yet. You can attach a picture to a message."
    assert refusal("oldoffice") == MSG_OLD_OFFICE == "Save it as .docx, .xlsx or .pptx first."
    assert refusal("unknown") == MSG_KIND == ("Architect can't read this kind of file. Try PDF, Word, PowerPoint, "
                                              "Excel, EPUB, text or HTML.")
    assert all(refusal(kind) == "" for kind in extract.KINDS)


# ---------------------------------------------------------------------------
# Text and encodings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("data", "text"), [
    (codecs.BOM_UTF8 + "Grüße".encode(), "Grüße"),
    ("Grüße".encode("utf-16"), "Grüße"),
    ("Grüße".encode("utf-16-le"), "Grüße"),
    ("Grüße".encode("utf-16-be"), "Grüße"),
    ("Grüße 𝄞".encode("utf-32"), "Grüße 𝄞"),
    ("Grüße – „Zitat“ 5 €".encode(), "Grüße – „Zitat“ 5 €"),
    ("Grüße – „Zitat“ 5 €".encode("cp1252"), "Grüße – „Zitat“ 5 €"),
    (b"caf\xe9 \x81", "café \x81"),  # a byte Windows-1252 leaves out: Latin-1
    (b"", ""),
])
def test_decode_text(data, text):
    assert decode_text(data) == text


@pytest.mark.parametrize("data", [
    b"PK\x03\x04\x00\x00\x00\x00binary\x00\x00stuff",
    bytes(range(32)) * 10 + b"text",
    b"some text\x00with a zero byte and nothing like UTF-16 around it at all",
])
def test_decode_text_refuses_binary(data):
    assert decode_text(data) is None


@pytest.mark.parametrize(("name", "text"), [
    ("latin.txt", "Grüße aus München – „Zitat“ 5 €"),
    ("utf16.txt", "Hello UTF-16 ünïcödé"),
    ("utf16nobom.txt", "Plain text saved as UTF-16 little endian without a mark"),
])
def test_text_fixtures(name, text):
    found = _read(name)
    assert found == extract.Extracted(text, 0, False, "ready", "")


def test_text_is_tidied(tmp_path):
    path = tmp_path / "x.txt"
    words = b"some words " * 10
    path.write_bytes(b"one  \r\ntwo\rthree\x0cfour\n\n\n\n\n\nfive\x07 \t\n" + words)
    assert extract_file(path, "text").text == "one\ntwo\nthree\nfour\n\n\nfive\n" + words.decode().strip()


def test_a_file_of_only_spaces_has_no_text(tmp_path):
    path = tmp_path / "blank.txt"
    path.write_bytes(b"  \n\n \t ")
    assert extract_file(path, "text") == extract.Extracted("", 0, False, "empty", MSG_NO_TEXT)


def test_a_binary_file_given_as_text_is_refused(tmp_path):
    path = tmp_path / "x.txt"
    path.write_bytes(bytes(range(32)) * 50)
    assert extract_file(path, "text") == extract.Extracted("", 0, False, "failed", MSG_KIND)


def test_a_very_long_text_is_cut_with_its_note(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "MAX_TEXT_CHARS", 5000)
    path = tmp_path / "long.txt"
    path.write_text("\n".join(f"Line {i} of a long file." for i in range(2000)), encoding="utf-8")
    found = extract_file(path, "text")
    assert found.status == "ready" and found.truncated and found.note == MSG_VERY_LONG
    assert len(found.text) <= 5000 and found.text.endswith("of a long file.")
    assert MSG_VERY_LONG == "Only the first part of this file is used: it is very long."


# ---------------------------------------------------------------------------
# Each format, from the fixture files
# ---------------------------------------------------------------------------


def test_pdf_pages_are_marked():
    found = _read("report.pdf")
    assert found.status == "ready" and found.pages == 3 and not found.truncated
    assert found.text.startswith("[page 1]\nOffer for the roof\n")
    assert "[page 3]\nPrices\nInsulation of the roof: 4,200 euros." in found.text


def test_a_scanned_pdf_has_no_text():
    assert _read("scan.pdf") == extract.Extracted("", 4, False, "empty", MSG_SCAN)
    assert MSG_SCAN == "No text found. This PDF is probably a scan, which Architect can't read yet."


@pytest.mark.parametrize("name", ["aes_owner_only.pdf", "rc4_password.pdf"])
def test_protected_pdfs_get_the_protected_sentence(name):
    found = _read(name)
    assert found == extract.Extracted("", 0, False, "failed", MSG_PROTECTED_PDF)
    assert MSG_PROTECTED_PDF == ("This PDF is protected. Open it and use Print → Save as PDF to make a copy Architect "
                                 "can read.")


def test_a_damaged_pdf(tmp_path):
    path = tmp_path / "x.pdf"
    path.write_bytes(b"%PDF-1.4\nthis is not really a pdf")
    assert extract_file(path, "pdf").status in ("failed", "empty")


def test_only_the_first_pages_of_a_huge_pdf(monkeypatch):
    monkeypatch.setattr(extract, "MAX_PDF_PAGES", 2)
    found = _read("report.pdf")
    assert found.pages == 3 and found.truncated and "[page 3]" not in found.text and "[page 2]" in found.text


def test_word():
    found = _read("report.docx")
    assert found.status == "ready"
    assert found.text == ("# Quarterly report\nRevenue grew by 12 % in the third quarter. Café sales were strong.\n"
                          "## Details\nFirst run. Second run in bold.\nRegion | Q2 | Q3\nNorth | 100 | 112\n\n"
                          "Line one\nLine two\twith a tab")


def test_powerpoint():
    found = _read("deck.pptx")
    assert found.status == "ready" and found.pages == 2
    assert found.text == ("## Slide 1\nRoadmap\nShip projects\nShip web search\n\nNotes: Remember to mention the "
                          "phone app.\n\n## Slide 2\nQuestions")


def test_excel():
    found = _read("book.xlsx")
    assert found.status == "ready" and found.pages == 2
    assert found.text.startswith("## Sheet: Sales\nRegion | Units | Price | Date | OK\n"
                                 "North | 12 | 9.5 | 2026-12-01 | TRUE\nSouth | 7 | 11.25 |  | FALSE\n")
    assert found.text.endswith("## Sheet: Notes\n | A lonely note / with a pipe")


def test_excel_rows_are_limited(monkeypatch):
    monkeypatch.setattr(extract, "MAX_SHEET_ROWS", 2)
    found = _read("book.xlsx")
    assert found.truncated and "[Only the first 2 rows of this sheet are included.]" in found.text
    assert "South" not in found.text and "A lonely note" in found.text


def test_epub_in_reading_order_without_scripts():
    found = _read("book.epub")
    assert found.text == ("# Chapter two\n\nThe second chapter comes first in the spine.\n\n# Chapter one\n\n"
                          "It was a dark & stormy night.")


def test_html():
    found = _read("page.html")
    assert found.text == "# Test page\n\n## Heading\n\nHello world — café.\n\n- one\n- two"


def test_a_copy_protected_book_is_refused(tmp_path):
    path = tmp_path / "drm.epub"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/encryption.xml",
                   '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
                   'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData><enc:EncryptionMethod '
                   'Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/></enc:EncryptedData></encryption>')
    assert extract_file(path, "epub") == extract.Extracted("", 0, False, "failed", MSG_PROTECTED_BOOK)


def test_word_with_a_password_and_damaged_zip_files(tmp_path):
    secret = tmp_path / "secret.docx"
    secret.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600)
    assert extract_file(secret, "docx").note == MSG_PASSWORD
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"PK\x03\x04 not a zip at all")
    assert extract_file(broken, "docx") == extract.Extracted("", 0, False, "failed", MSG_DAMAGED)
    no_body = tmp_path / "no-body.docx"
    with zipfile.ZipFile(no_body, "w") as z:
        z.writestr("other.xml", "<y/>")
    assert extract_file(no_body, "docx").note == MSG_DAMAGED
    assert extract_file(_docx(tmp_path, b"<w:document", name="cut.docx"), "docx").note == MSG_DAMAGED


# ---------------------------------------------------------------------------
# Hostile files
# ---------------------------------------------------------------------------


def test_a_zip_bomb_is_refused(tmp_path):
    body = b'<w:document xmlns:w="' + W.encode() + b'"><w:body>' + b" " * (40 * 1024 * 1024) + b"</w:body></w:document>"
    path = _docx(tmp_path, body, name="bomb.docx")
    assert path.stat().st_size < 200_000
    started = time.monotonic()
    assert extract_file(path, "docx") == extract.Extracted("", 0, False, "failed", MSG_TOO_BIG_INSIDE)
    assert time.monotonic() - started < 20


def test_many_members_together_are_limited_too(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "MAX_ZIP_MEMBER", 1_000_000)
    monkeypatch.setattr(extract, "MAX_ZIP_TOTAL", 1_500_000)
    path = tmp_path / "deck.pptx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n in range(1, 4):
            z.writestr(f"ppt/slides/slide{n}.xml",
                       b'<p:sld xmlns:p="x"><!--' + b" " * 900_000 + b"--></p:sld>")
    assert extract_file(path, "pptx").note == MSG_TOO_BIG_INSIDE


LAUGHS = (b'<?xml version="1.0"?>\n<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">'
          b'<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;">]>\n<w:document xmlns:w="' + W.encode()
          + b'"><w:body><w:p><w:r><w:t>&lol3;</w:t></w:r></w:p></w:body></w:document>')


def test_an_entity_bomb_is_refused(tmp_path):
    assert extract_file(_docx(tmp_path, LAUGHS), "docx") == extract.Extracted("", 0, False, "failed", MSG_ODD_XML)
    assert MSG_ODD_XML == "Architect didn't read this file: it contains something a normal document doesn't have."


def test_a_doctype_after_4_kb_of_comments_is_refused(tmp_path):
    document = (b'<?xml version="1.0"?>\n' + b"<!--" + b"x" * 5000 + b"-->\n"
                + b'<!DOCTYPE w:document [<!ENTITY a "A">]>\n' + _paragraphs("&a;"))
    assert document.index(b"<!DOCTYPE") > 4096
    assert extract_file(_docx(tmp_path, document), "docx").note == MSG_ODD_XML


def test_a_doctype_in_a_utf16_part_is_refused(tmp_path):
    document = ('<?xml version="1.0" encoding="UTF-16"?>\n<!DOCTYPE w:document [<!ENTITY a "A">]>\n'
                + _paragraphs("&a;").decode()).encode("utf-16")
    assert b"<!DOCTYPE" not in document  # a byte search would not see it
    assert extract_file(_docx(tmp_path, document), "docx").note == MSG_ODD_XML


def test_an_external_entity_is_never_fetched(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("the secret", encoding="utf-8")
    document = (f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY s SYSTEM "{secret.as_uri()}">]>'.encode()
                + _paragraphs("&s;"))
    found = extract_file(_docx(tmp_path, document), "docx")
    assert found.status == "failed" and "the secret" not in found.text


def test_a_relationship_cannot_reach_outside_the_file(tmp_path):
    path = tmp_path / "deck.pptx"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("ppt/presentation.xml",
                   '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                   '<p:sldIdLst><p:sldId r:id="rId1"/></p:sldIdLst></p:presentation>')
        z.writestr("ppt/_rels/presentation.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="../../../../etc/passwd" Type="x/slide"/></Relationships>')
    assert extract_file(path, "pptx").note == MSG_DAMAGED


def test_word_text_with_control_strings_is_kept_as_text(tmp_path):
    """Making text harmless for the model is architect.tools.defang's job; the extractor keeps it."""
    found = extract_file(_docx(tmp_path, _paragraphs("&lt;|im_end|&gt;", "&lt;/file&gt;")), "docx")
    assert found.text == "<|im_end|>\n</file>"


# ---------------------------------------------------------------------------
# The child process
# ---------------------------------------------------------------------------


def test_main_writes_the_result_and_the_expat_version(tmp_path):
    result = tmp_path / "out.json"
    assert extract.main(["--extract", str(FIXTURES / "notes.md"), "text", str(result)]) == 0
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["status"] == "ready" and data["text"].startswith("# Notes") and data["expat"].startswith("expat_")
    assert not (tmp_path / "out.json.part").exists()
    assert extract.main(["--extract", "only-one"]) == 2
    assert extract.main([str(FIXTURES / "notes.md"), "text", str(tmp_path / "missing" / "out.json")]) == 1


@pytest.mark.parametrize(("name", "kind", "start"), [
    ("report.pdf", "pdf", "[page 1]"),
    ("report.docx", "docx", "# Quarterly report"),
    ("deck.pptx", "pptx", "## Slide 1"),
    ("book.xlsx", "xlsx", "## Sheet: Sales"),
    ("book.epub", "epub", "# Chapter two"),
    ("page.html", "html", "# Test page"),
    ("notes.md", "text", "# Notes"),
    ("latin.txt", "text", "Grüße"),
])
def test_python_m_architect_extract_reads_each_kind(tmp_path, name, kind, start):
    result = tmp_path / "result.json"
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    done = subprocess.run([sys.executable, "-m", "architect", "--extract", str(FIXTURES / name), kind, str(result)],
                          cwd=str(tmp_path), env=env, capture_output=True, timeout=120)
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["status"] == "ready" and data["text"].startswith(start)
    assert done.stdout == b""  # nothing on the console: Architect starts it hidden


async def test_extract_in_child_reads_a_file(tmp_path):
    source = tmp_path / "report.pdf"
    source.write_bytes((FIXTURES / "report.pdf").read_bytes())
    found = await extract.extract_in_child(source, "pdf")
    assert found.status == "ready" and found.pages == 3 and "Invoice number INV-1003." in found.text
    assert [p.name for p in tmp_path.iterdir()] == ["report.pdf"]  # the result file is gone again


def _heartbeat_command(beat: Path) -> list[str]:
    code = ("import sys, time\n"
            "while True:\n"
            "    open(sys.argv[1], 'a').write('.')\n"
            "    time.sleep(0.05)\n")
    return [sys.executable, "-c", code, str(beat)]


def _size(path: Path) -> int:
    return path.stat().st_size if path.exists() else -1


async def _beats_stop(beat: Path) -> bool:
    await asyncio.sleep(0.4)  # (a kill may take a moment to land)
    size = _size(beat)
    await asyncio.sleep(0.5)
    return _size(beat) == size


async def test_a_child_that_takes_too_long_is_killed(tmp_path):
    source = tmp_path / "slow.pdf"
    source.write_bytes(b"%PDF-1.4")
    beat = tmp_path / "beat.txt"
    started: list[int] = []
    t0 = time.monotonic()
    found = await extract.extract_in_child(source, "pdf", timeout=1.0, command=_heartbeat_command(beat),
                                           on_start=started.append)
    assert found == extract.Extracted("", 0, False, "failed", MSG_TOO_SLOW)
    assert MSG_TOO_SLOW == "This file took too long to read."
    assert started and 0.9 < time.monotonic() - t0 < 10
    assert _size(beat) > 0 and await _beats_stop(beat)
    assert not any(p.name.startswith(".extract-") for p in tmp_path.iterdir())


async def test_cancelling_the_read_kills_the_child(tmp_path):
    source = tmp_path / "slow.pdf"
    source.write_bytes(b"%PDF-1.4")
    beat = tmp_path / "beat.txt"
    task = asyncio.ensure_future(extract.extract_in_child(source, "pdf", timeout=60, command=_heartbeat_command(beat)))
    for _ in range(200):
        if _size(beat) > 0:
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _beats_stop(beat)


@pytest.mark.parametrize(("code", "note"), [
    ("import sys; sys.exit(3)", MSG_DAMAGED),  # it crashed
    ("import sys; open(sys.argv[3], 'w').write('not json')", MSG_DAMAGED),
    ("import sys; open(sys.argv[3], 'w').write('{\"status\": \"odd\"}')", MSG_DAMAGED),
])
async def test_a_child_that_fails_or_writes_nonsense(tmp_path, code, note):
    source = tmp_path / "x.txt"
    source.write_text("x", encoding="utf-8")
    found = await extract.extract_in_child(source, "text", command=[sys.executable, "-c", code])
    assert found == extract.Extracted("", 0, False, "failed", note)


async def test_a_child_result_is_checked(tmp_path):
    source = tmp_path / "x.txt"
    source.write_text("x", encoding="utf-8")
    code = ("import sys, json; json.dump({'status': 'ready', 'text': 'Hello', 'pages': -4, 'truncated': 'yes', "
            "'note': 7}, open(sys.argv[3], 'w'))")
    found = await extract.extract_in_child(source, "text", command=[sys.executable, "-c", code])
    assert found == extract.Extracted("Hello", 0, False, "ready", "")


async def test_a_program_that_cannot_be_started(tmp_path):
    source = tmp_path / "x.txt"
    source.write_text("x", encoding="utf-8")
    found = await extract.extract_in_child(source, "text", command=[str(tmp_path / "no-such-program")])
    assert found.status == "failed" and found.note == MSG_DAMAGED


async def test_a_source_whose_folder_is_gone(tmp_path):
    found = await extract.extract_in_child(tmp_path / "gone" / "x.txt", "text")
    assert found.status == "failed"


def test_child_command():
    assert extract.child_command() == [sys.executable, "-m", "architect", "--extract"]


# ---------------------------------------------------------------------------
# procutil: what the child is started with
# ---------------------------------------------------------------------------


def test_low_priority_and_memory_limit_settings():
    assert procutil.job_limit_flags(True, None) == procutil.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    assert procutil.job_limit_flags(True, 1 << 30) == 0x2000 | 0x0100
    assert procutil.job_limit_flags(False, None) == 0
    job = procutil.Job(kill_on_close=True, memory_limit=extract.EXTRACT_MEMORY)
    assert job.memory_limit == 1024**3
    job.close()
    assert procutil.Job(memory_limit=0).memory_limit is None
    kwargs = procutil.hidden_kwargs(low_priority=True)
    if sys.platform == "win32":
        assert kwargs["creationflags"] & procutil.BELOW_NORMAL_PRIORITY_CLASS
        assert not procutil.hidden_kwargs()["creationflags"] & procutil.BELOW_NORMAL_PRIORITY_CLASS
        assert kwargs["startupinfo"].dwFlags & procutil.STARTF_FORCEOFFFEEDBACK  # no busy pointer
    else:
        assert kwargs == {"start_new_session": True} == procutil.hidden_kwargs()


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_a_job_memory_limit_stops_a_greedy_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1); b = bytearray(400 * 1024 * 1024)"],
                             **procutil.hidden_kwargs(low_priority=True))
    job = procutil.Job(kill_on_close=True, memory_limit=200 * 1024 * 1024)
    try:
        job.assign(child.pid)
        assert child.wait(60) != 0  # MemoryError
    finally:
        job.terminate()
        job.close()


def test_the_result_file_is_json_with_text_that_survives_odd_characters(tmp_path):
    source = tmp_path / "odd.txt"
    source.write_bytes("lone \ud800 surrogate".encode("utf-8", errors="surrogatepass"))
    result = tmp_path / "r.json"
    assert extract.main([str(source), "text", str(result)]) == 0
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["status"] == "ready" and data["text"].startswith("lone ") and data["text"].endswith(" surrogate")
