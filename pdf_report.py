"""
Alcove-branded PDF reports, sent back on WhatsApp as a document.

The model fills a small structure (title, subtitle, sections of text and
tables); this module lays it out with reportlab on A4, in the house colours
(navy / gold / teal). Text is in English: reportlab does not shape Bengali or
Devanagari, and task names are English in the data anyway. The DejaVu fonts
are bundled (fonts/) so ₹ and other symbols print inside the container too.
"""

import io
from datetime import datetime
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer,
                                TableStyle)
from xml.sax.saxutils import escape

NAVY = colors.HexColor("#13294b")
GOLD = colors.HexColor("#c9a227")
TEAL = colors.HexColor("#1f8a8a")
ZEBRA = colors.HexColor("#f2f5f9")
MAX_ROWS = 1500

_FONTS = Path(__file__).resolve().parent / "fonts"
_registered = []


def _fonts():
    if not _registered:
        try:
            pdfmetrics.registerFont(TTFont("AlcoveSans", str(_FONTS / "DejaVuSans.ttf")))
            pdfmetrics.registerFont(TTFont("AlcoveSans-Bold", str(_FONTS / "DejaVuSans-Bold.ttf")))
            _registered[:] = ["AlcoveSans", "AlcoveSans-Bold"]
        except Exception:  # noqa: BLE001 - fall back to the built-in font
            _registered[:] = ["Helvetica", "Helvetica-Bold"]
    return _registered


def _styles():
    reg, bold = _fonts()
    return {
        "title": ParagraphStyle("t", fontName=bold, fontSize=18, leading=22, textColor=NAVY),
        "sub": ParagraphStyle("s", fontName=reg, fontSize=10, leading=13, textColor=colors.HexColor("#555b66")),
        "h": ParagraphStyle("h", fontName=bold, fontSize=12.5, leading=16, textColor=NAVY, spaceBefore=8,
                            spaceAfter=4),
        "p": ParagraphStyle("p", fontName=reg, fontSize=9.5, leading=13, alignment=TA_LEFT),
        "cell": ParagraphStyle("c", fontName=reg, fontSize=8, leading=10),
        "head": ParagraphStyle("hc", fontName=bold, fontSize=8, leading=10, textColor=colors.white),
    }


def _para(text, style):
    return Paragraph(escape(str(text if text is not None else "")).replace("\n", "<br/>"), style)


def build(title, subtitle="", sections=None, prepared_for=""):
    """PDF bytes. sections: [{"heading", "text", "table": {"columns", "rows"}}]."""
    st = _styles()
    sections = sections or []
    wide = any(len((s.get("table") or {}).get("columns") or []) > 7 for s in sections)
    pagesize = landscape(A4) if wide else A4
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=20 * mm, bottomMargin=16 * mm, title=title,
                            author="Alcove Realty - Executive Assistant")
    width = pagesize[0] - doc.leftMargin - doc.rightMargin
    stamp = datetime.now().strftime("%d %b %Y, %H:%M")

    story = [_para(title, st["title"]), Spacer(1, 3)]
    meta = " · ".join(x for x in (subtitle, f"Prepared for {prepared_for}" if prepared_for else "",
                                  f"Generated {stamp}") if x)
    story += [_para(meta, st["sub"]), Spacer(1, 8)]

    for sec in sections:
        block = []
        if sec.get("heading"):
            block.append(_para(sec["heading"], st["h"]))
        if sec.get("text"):
            block += [_para(sec["text"], st["p"]), Spacer(1, 5)]
        table = sec.get("table") or {}
        cols = [str(c) for c in (table.get("columns") or [])]
        rows = table.get("rows") or []
        if cols:
            data = [[_para(c, st["head"]) for c in cols]]
            for r in rows[:MAX_ROWS]:
                vals = r if isinstance(r, (list, tuple)) else [r.get(c) for c in cols]
                vals = list(vals) + [""] * (len(cols) - len(vals))
                data.append([_para(v, st["cell"]) for v in vals[:len(cols)]])
            t = LongTable(data, colWidths=[width / len(cols)] * len(cols), repeatRows=1)
            t.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), NAVY),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ZEBRA]),
                ("LINEBELOW", (0, 0), (-1, 0), 1.2, GOLD),
                ("GRID", (0, 1), (-1, -1), 0.25, colors.HexColor("#d5dae3")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]))
            if len(rows) > MAX_ROWS:
                block += [t, _para(f"{len(rows) - MAX_ROWS} more rows not shown.", st["sub"])]
            else:
                block.append(t)
            block.append(Spacer(1, 8))
        story.append(KeepTogether(block[:2]) if len(block) > 2 else KeepTogether(block))
        story += block[2:]

    reg, bold = _fonts()

    def _frame(canvas, d):
        canvas.saveState()
        w, h = pagesize
        canvas.setFillColor(NAVY)
        canvas.rect(0, h - 11 * mm, w, 11 * mm, fill=1, stroke=0)
        canvas.setFillColor(GOLD)
        canvas.rect(0, h - 11.8 * mm, w, 0.8 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont(bold, 10)
        canvas.drawString(14 * mm, h - 7.2 * mm, "ALCOVE REALTY")
        canvas.setFont(reg, 8.5)
        canvas.drawRightString(w - 14 * mm, h - 7.2 * mm, "Executive Assistant · Systems Team")
        canvas.setFillColor(TEAL)
        canvas.setFont(reg, 7.5)
        canvas.drawString(14 * mm, 8 * mm, "Confidential: for internal use at Alcove Realty")
        canvas.drawRightString(w - 14 * mm, 8 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=_frame, onLaterPages=_frame)
    return buf.getvalue()
