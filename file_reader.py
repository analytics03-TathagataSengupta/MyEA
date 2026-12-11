"""
Turns a file into something the model can read (owner, 11-Dec-2026: "allow to
read attachments").

  * photos (JPEG / PNG / GIF / WEBP)  → an image block; large photos are
    shrunk so they fit the API's image limits
  * PDF                               → a document block (the model reads the
    pages, scanned ones included)
  * Excel (.xlsx / .xlsm), CSV, text, JSON → text, sheet by sheet
  * Word (.docx)                      → its text
  * anything else                     → a short "can't read this kind" note

blocks(data, name, mime) returns (content_blocks, summary). The blocks go into
the user message after the tool results (assistant.py), so the model sees the
file itself; summary is the tool's JSON answer.
"""

import base64
import csv
import io
import re
import zipfile
from xml.etree import ElementTree

IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGE_BYTES = 3_500_000           # well inside the API's per-image limit once base64'd
MAX_IMAGE_SIDE = 2000
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 120_000
MAX_SHEET_ROWS = 3000


class FileReadError(Exception):
    pass


def _kind(name, mime):
    n = (name or "").lower()
    m = (mime or "").lower().split(";")[0].strip()
    if m in IMAGE_MIMES or n.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
        return "image"
    if m == "application/pdf" or n.endswith(".pdf"):
        return "pdf"
    if n.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in m:
        return "xlsx"
    if n.endswith(".csv") or m in ("text/csv", "application/csv"):
        return "csv"
    if n.endswith(".docx") or "wordprocessingml" in m:
        return "docx"
    if m.startswith("text/") or n.endswith((".txt", ".json", ".md", ".log", ".xml", ".html", ".htm")):
        return "text"
    return "other"


def _image(data, mime):
    m = (mime or "image/jpeg").split(";")[0].strip().lower()
    if m not in IMAGE_MIMES:
        m = "image/jpeg"
    if len(data) > MAX_IMAGE_BYTES:
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(data))
            im = im.convert("RGB")
            im.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            out = io.BytesIO()
            q = 85
            im.save(out, "JPEG", quality=q)
            while out.tell() > MAX_IMAGE_BYTES and q > 40:
                q -= 15
                out = io.BytesIO()
                im.save(out, "JPEG", quality=q)
            data, m = out.getvalue(), "image/jpeg"
        except Exception as exc:  # noqa: BLE001
            raise FileReadError(f"The photo is too large to read ({len(data) // 1024} KB) and could not be shrunk.") from exc
    return {"type": "image", "source": {"type": "base64", "media_type": m,
                                        "data": base64.standard_b64encode(data).decode("ascii")}}


def _xlsx_text(data):
    try:
        import openpyxl
    except ImportError as exc:
        raise FileReadError("Excel files need openpyxl on the server.") from exc
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_SHEET_ROWS:
                rows.append(f"... more rows not shown (sheet has over {MAX_SHEET_ROWS})")
                break
            if row is None or all(v is None or str(v).strip() == "" for v in row):
                continue
            rows.append(" | ".join("" if v is None else str(v) for v in row).rstrip(" |"))
        parts.append(f"## Sheet: {ws.title}\n" + "\n".join(rows))
    return "\n\n".join(parts)


def _csv_text(data):
    txt = _decode(data)
    out = []
    for i, row in enumerate(csv.reader(io.StringIO(txt))):
        if i >= MAX_SHEET_ROWS:
            out.append("... more rows not shown")
            break
        out.append(" | ".join(row))
    return "\n".join(out)


def _docx_text(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise FileReadError("This Word file could not be opened.") from exc
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ElementTree.fromstring(xml)
    paras = []
    for p in root.iter(ns + "p"):
        t = "".join(x.text or "" for x in p.iter(ns + "t"))
        if t.strip():
            paras.append(t)
    return "\n".join(paras)


def _decode(data):
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def blocks(data, name, mime):
    """(content_blocks, summary) for one file."""
    kind = _kind(name, mime)
    size = len(data or b"")
    if not data:
        raise FileReadError("The file is empty.")
    if kind == "image":
        return [_image(data, mime)], {"file": name, "kind": "photo", "size_kb": size // 1024,
                                      "note": "The photo is shown to you below this result."}
    if kind == "pdf":
        if size > MAX_PDF_BYTES:
            raise FileReadError(f"The PDF is {size // (1024 * 1024)} MB; up to {MAX_PDF_BYTES // (1024 * 1024)} MB can be read.")
        doc = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                              "data": base64.standard_b64encode(data).decode("ascii")},
               "title": (name or "document.pdf")[:200]}
        return [doc], {"file": name, "kind": "PDF", "size_kb": size // 1024,
                       "note": "The PDF is shown to you below this result."}
    if kind in ("xlsx", "csv", "docx", "text"):
        text = {"xlsx": _xlsx_text, "csv": _csv_text, "docx": _docx_text, "text": _decode}[kind](data)
        cut = len(text) > MAX_TEXT_CHARS
        text = re.sub(r"\n{3,}", "\n\n", text)[:MAX_TEXT_CHARS]
        body = f"[Contents of {name}]\n{text}" + ("\n[... cut: the file is longer]" if cut else "")
        return [{"type": "text", "text": body}], {"file": name, "kind": kind, "size_kb": size // 1024,
                                                  "cut": cut, "note": "The contents are below this result."}
    raise FileReadError(f"I can read photos, PDFs, Excel/CSV, Word and text files; {name or 'this file'} "
                        f"({mime or 'unknown type'}) is another kind.")
