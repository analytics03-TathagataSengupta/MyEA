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

from reportlab.graphics.charts.barcharts import HorizontalBarChart, VerticalBarChart
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.charts.linecharts import HorizontalLineChart
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.shapes import Drawing, String
from reportlab.graphics.widgets.markers import makeMarker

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


# Series colours: navy, teal, gold, then muted tones (brand first).
PALETTE = [colors.HexColor(c) for c in ("#13294b", "#1f8a8a", "#c9a227", "#7a8aa6", "#b5543c",
                                        "#5b9b5b", "#8e6bb0", "#d08a2e")]
MAX_POINTS = 40


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def chart(spec, width, reg="Helvetica"):
    """A reportlab Drawing for {"type": bar|hbar|line|pie|stacked, "title",
    "labels": [...], "series": [{"name", "values": [...]}]}. None if empty."""
    kind = (spec.get("type") or "bar").lower()
    labels = [str(x)[:28] for x in (spec.get("labels") or [])][:MAX_POINTS]
    series = [s for s in (spec.get("series") or []) if s.get("values")][:len(PALETTE)]
    if not labels or not series:
        return None
    # Line charts keep gaps (None) for missing points instead of drawing them as 0.
    conv = (lambda v: None if v is None or v == "" else _num(v)) if kind == "line" else _num
    pad = None if kind == "line" else 0.0
    data = [[conv(v) for v in (s.get("values") or [])[:len(labels)]] +
            [pad] * max(0, len(labels) - len(s.get("values") or [])) for s in series]
    if kind == "line" and all(v is None for r in data for v in r):
        return None
    if kind == "hbar":                  # reportlab draws the first category at the bottom
        labels, data = labels[::-1], [r[::-1] for r in data]
    h = 200 if kind != "hbar" else max(160, 16 * len(labels) + 50)
    d = Drawing(width, h + 24)
    if spec.get("title"):
        d.add(String(0, h + 10, str(spec["title"])[:90], fontName=reg, fontSize=10, fillColor=NAVY))
    names = [str(s.get("name") or f"Series {i + 1}")[:30] for i, s in enumerate(series)]
    if kind == "pie":
        pc = Pie()
        size = min(h - 20, width * 0.45)
        pc.x, pc.y, pc.width, pc.height = 10, 10, size, size
        pc.data = data[0]
        pc.labels = None
        pc.slices.strokeColor = colors.white
        for i in range(len(labels)):
            pc.slices[i].fillColor = PALETTE[i % len(PALETTE)]
        d.add(pc)
        lg = Legend()
        lg.x, lg.y = size + 40, h - 20
        lg.fontName, lg.fontSize = reg, 7.5
        total = sum(data[0]) or 1
        lg.colorNamePairs = [(PALETTE[i % len(PALETTE)], f"{labels[i]}  {data[0][i]:g} ({100 * data[0][i] / total:.0f}%)")
                             for i in range(len(labels))]
        d.add(lg)
        return d
    if kind == "line":
        c = HorizontalLineChart()
    elif kind == "hbar":
        c = HorizontalBarChart()
    else:
        c = VerticalBarChart()
        if kind == "stacked":
            c.categoryAxis.style = "stacked"
    left = 120 if kind == "hbar" else 40
    c.x, c.y = left, 40 if kind != "hbar" else 20
    c.width = width - left - (110 if len(series) > 1 else 15)
    c.height = h - (60 if kind != "hbar" else 30)
    c.data = data
    c.categoryAxis.categoryNames = labels
    c.categoryAxis.labels.fontName = c.valueAxis.labels.fontName = reg
    c.categoryAxis.labels.fontSize = c.valueAxis.labels.fontSize = 7
    if kind not in ("hbar",):
        c.categoryAxis.labels.angle = 30 if len(labels) > 6 else 0
        c.categoryAxis.labels.boxAnchor = "ne" if len(labels) > 6 else "n"
    c.valueAxis.valueMin = min(0, min((v for r in data for v in r if v is not None), default=0))
    c.valueAxis.gridStrokeColor = colors.HexColor("#d5dae3")
    c.valueAxis.visibleGrid = True
    for i in range(len(series)):
        if kind == "line":
            c.lines[i].strokeColor = PALETTE[i]
            c.lines[i].strokeWidth = 1.8
            c.lines[i].symbol = makeMarker("FilledCircle", size=3.5, fillColor=PALETTE[i],
                                           strokeColor=PALETTE[i])
        else:
            c.bars[i].fillColor = PALETTE[i]
            c.bars[i].strokeColor = None
    d.add(c)
    if len(series) > 1:
        lg = Legend()
        lg.x, lg.y = width - 100, h - 10
        lg.fontName, lg.fontSize = reg, 7.5
        lg.colorNamePairs = [(PALETTE[i], names[i]) for i in range(len(series))]
        d.add(lg)
    return d


def build(title, subtitle="", sections=None, prepared_for=""):
    """PDF bytes. sections: [{"heading", "text", "chart"/"charts": [chart spec], "table": {"columns", "rows"}}]."""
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
        for spec in (sec.get("charts") or ([sec["chart"]] if sec.get("chart") else [])):
            try:
                dr = chart(spec, width, _fonts()[0])
            except Exception:  # noqa: BLE001 - a bad chart must not lose the report
                dr = None
            if dr is not None:
                block += [dr, Spacer(1, 8)]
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
