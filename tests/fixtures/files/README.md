# Project-file fixtures

What `tests/test_extract.py`, `tests/test_projects.py` and `tests/test_main.py` read: one small
file of every kind Architect reads for a project.

| File | What it is |
|---|---|
| `report.pdf` | Three pages of text, written by hand |
| `scan.pdf` | Four pages without text, as a scanned paper has |
| `aes_owner_only.pdf` | `report.pdf` protected with AES-256 and an owner password only (readable with a program that has `cryptography`, which Architect does not have) |
| `rc4_password.pdf` | `report.pdf` protected with RC4 and a password to open it |
| `report.docx`, `deck.pptx`, `book.xlsx` | Written by python-docx, python-pptx and openpyxl, as people's programs write them |
| `book.epub` | Two chapters whose reading order differs from their file order, a script, a space in a file name |
| `page.html`, `notes.md` | HTML and Markdown |
| `latin.txt`, `utf16.txt`, `utf16nobom.txt` | Windows-1252, UTF-16 with a byte-order mark, UTF-16 without one |

`make_fixtures.py` writes them all again (see its first lines for what it needs). The hostile
files (a zip bomb, an entity bomb, a document type after 4 KB of comments or in a UTF-16 part) are
made by the tests themselves, so that nothing harmful sits in the repository.

The author fields of the Office files say `Alex`.
