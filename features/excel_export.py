"""
Excel export (asked Dec 2026: "give me in excel format of old bills and new
bills ... PLEASE SET THE EXCEL ALPHABETICALLY").

export_excel builds a styled .xlsx from rows the model already fetched with
the normal (scoped) tools, or from the last table an insight_* tool produced
in this answer (state["last_table"], so a long list need not pass through the
model), and attaches it to the reply the way send_signed_flowchart does
(state["files"], at most 5 per answer).

Sorting: alphabetical (case-insensitive) or numeric per column, ascending or
descending, several columns allowed. group_by puts each value of a column on
its own sheet (e.g. 'Old bills' / 'New bills'); `sheets` takes several
ready-made tables instead.

Cells are always written as values, never formulas (a text starting with
'=' stays text), so data cannot turn into a live formula in the file.

Needs openpyxl (pip install openpyxl; not yet in requirements.txt).
"""

import io
import re
from datetime import date, datetime

import tasks

NAME = "excel_export"
PROMPT = ("- Excel: when someone asks for Excel / a spreadsheet, first fetch the data with the normal tools "
          "(get_tasks, get_fms_pending, insight_*, ...), then call export_excel with those rows (or "
          "use_last_table=true right after an insight_* tool) and the sort they asked for (e.g. "
          "alphabetically by name); group_by or sheets for separate sheets (e.g. old vs new bills). Then say "
          "in one line that the Excel file is attached.")

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_ROWS = 20000
MAX_COLS = 40
MAX_SHEETS = 20
NAVY, GOLD, BAND = "1F2A44", "C9A227", "F2F4F8"


def available():
    try:
        import openpyxl  # noqa: F401
        return True
    except ImportError:
        return False


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").strip().replace(",", "")
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return float(s)
    return None


def _sort_key(v, mode):
    """Blanks always last; numbers numerically, text case-insensitively."""
    blank = v is None or str(v).strip() == ""
    if blank:
        return (1, 0, "")
    if mode != "text":
        n = _num(v)
        if n is not None:
            return (0, 0, n)
        if mode == "number":
            return (0, 1, str(v).strip().lower())
    return (0, 1, str(v).strip().lower())


def _sorted(rows, columns, sort_by, descending):
    specs = sort_by if isinstance(sort_by, list) else ([sort_by] if sort_by else [])
    for spec in reversed(specs):                     # stable sort, last key first
        if isinstance(spec, dict):
            col, desc, mode = spec.get("column"), bool(spec.get("descending", descending)), spec.get("as") or "auto"
        else:
            col, desc, mode = spec, descending, "auto"
        i = _col_index(columns, col)
        blanks = [r for r in rows if r[i] is None or str(r[i]).strip() == ""]
        full = [r for r in rows if not (r[i] is None or str(r[i]).strip() == "")]
        full.sort(key=lambda r: _sort_key(r[i], mode), reverse=desc)
        rows = full + blanks
    return rows


def _col_index(columns, col):
    if isinstance(col, int) and 0 <= col < len(columns):
        return col
    want = str(col or "").strip().lower()
    for i, c in enumerate(columns):
        if str(c).strip().lower() == want:
            return i
    for i, c in enumerate(columns):
        if want and want in str(c).strip().lower():
            return i
    raise tasks.ScopeError(f"No column '{col}'. Columns: " + ", ".join(map(str, columns)))


def _normalize(columns, rows):
    columns = [str(c)[:80] for c in (columns or [])][:MAX_COLS]
    if not columns and rows and isinstance(rows[0], dict):
        columns = [str(k)[:80] for k in rows[0].keys()][:MAX_COLS]
    if not columns:
        raise tasks.ScopeError("Give the column names (columns) and the rows.")
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            low = {str(k).strip().lower(): v for k, v in r.items()}
            out.append([r.get(c, low.get(c.strip().lower())) for c in columns])
        elif isinstance(r, (list, tuple)):
            out.append((list(r) + [None] * len(columns))[:len(columns)])
        else:
            out.append([r] + [None] * (len(columns) - 1))
    if len(out) > MAX_ROWS:
        raise tasks.ScopeError(f"At most {MAX_ROWS} rows per file.")
    return columns, out


def _sheet_name(name, used):
    base = re.sub(r"[\[\]:*?/\\]", " ", str(name or "Sheet")).strip()[:31] or "Sheet"
    n, out = 2, base
    while out.lower() in used:
        suffix = f" ({n})"
        out = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(out.lower())
    return out


def _cell_value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, (int, float, datetime, date)):
        return v
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v))
    if isinstance(v, dict):
        return ", ".join(f"{k}: {x}" for k, x in v.items())
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    return ILLEGAL_CHARACTERS_RE.sub("", str(v))[:32000]


def _write_sheet(wb, title, sheet_name, columns, rows, subtitle, used):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    ws = wb.create_sheet(_sheet_name(sheet_name, used))
    n = len(columns)
    thin = Side(style="thin", color="BFC5D2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws.cell(row=1, column=1, value=str(title)[:200]).font = Font(bold=True, size=14, color=NAVY)
    ws.cell(row=2, column=1, value=subtitle).font = Font(italic=True, size=9, color="555555")
    if n > 1:
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n)
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=n)
    head = 4
    for ci, c in enumerate(columns, 1):
        cell = ws.cell(row=head, column=ci, value=c)
        cell.data_type = "s"
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(left=thin, right=thin, top=thin, bottom=Side(style="medium", color=GOLD))
    widths = [len(str(c)) for c in columns]
    band = PatternFill("solid", fgColor=BAND)
    for ri, r in enumerate(rows, head + 1):
        for ci, v in enumerate(r, 1):
            val = _cell_value(v)
            cell = ws.cell(row=ri, column=ci)
            if isinstance(val, str):
                cell.value = val
                cell.data_type = "s"          # never a formula, even if it starts with '='
            else:
                cell.value = val
            if isinstance(val, (datetime, date)):
                cell.number_format = "dd-mmm-yyyy hh:mm" if isinstance(val, datetime) else "dd-mmm-yyyy"
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=isinstance(val, str) and len(val) > 40,
                                       horizontal="right" if isinstance(val, (int, float)) else "left")
            if (ri - head) % 2 == 0:
                cell.fill = band
            widths[ci - 1] = max(widths[ci - 1], min(len(str(val if val is not None else "")), 60))
    for ci, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(ci)].width = max(8, min(w + 2, 62))
    ws.row_dimensions[head].height = 30
    ws.freeze_panes = ws.cell(row=head + 1, column=1)
    if rows:
        ws.auto_filter.ref = f"A{head}:{get_column_letter(n)}{head + len(rows)}"
    ws.cell(row=head + len(rows) + 2, column=1, value=f"{len(rows)} row(s)").font = Font(italic=True, size=9)
    return ws


def _file_name(title):
    base = re.sub(r"[^A-Za-z0-9 _-]", "", str(title or "Alcove export")).strip().replace(" ", "_")[:60] or "Alcove_export"
    return f"{base}_{tasks.now():%Y%m%d_%H%M}.xlsx"


def build(title, sheets, prepared_for=""):
    """sheets: [(sheet name, columns, rows)] -> xlsx bytes."""
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    used = set()
    stamp = f"Generated {tasks.now():%d %b %Y %H:%M}" + (f" for {prepared_for}" if prepared_for else "")
    for name, columns, rows in sheets:
        _write_sheet(wb, title, name, columns, rows, stamp, used)
    wb.properties.title = str(title)[:200]
    wb.properties.creator = "Alcove Executive Assistant"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export(scope, args, state):
    if not available():
        return {"ok": False, "error": "Excel export needs the openpyxl package on the bot server "
                                      "(pip install openpyxl); it is not installed. Offer a PDF instead."}
    files = state.setdefault("files", [])
    if len(files) >= 5:
        raise tasks.ScopeError("At most 5 files per answer.")
    title = str(args.get("title") or "").strip()
    sort_by, desc = args.get("sort_by"), bool(args.get("descending"))
    plan = []                                         # [(sheet name, columns, rows)]
    if args.get("sheets"):
        for sh in args["sheets"][:MAX_SHEETS]:
            cols, rows = _normalize(sh.get("columns") or args.get("columns"), sh.get("rows"))
            plan.append((sh.get("name") or "Sheet", cols, rows))
    else:
        if args.get("use_last_table"):
            last = state.get("last_table")
            if not last:
                raise tasks.ScopeError("No table from an insight tool in this answer: fetch the data first, "
                                       "then pass columns and rows.")
            cols, rows = _normalize(last["columns"], last["rows"])
            title = title or last.get("title") or "Report"
        else:
            cols, rows = _normalize(args.get("columns"), args.get("rows"))
        group = args.get("group_by")
        if group:
            gi = _col_index(cols, group)
            groups = {}
            for r in rows:
                groups.setdefault(str(r[gi]).strip() if r[gi] not in (None, "") else "(blank)", []).append(r)
            if len(groups) > MAX_SHEETS:
                raise tasks.ScopeError(f"'{group}' has {len(groups)} values; at most {MAX_SHEETS} sheets.")
            order = sorted(groups, key=lambda g: _sort_key(g, "auto"))
            if args.get("summary_sheet", True):
                plan.append(("All", cols, rows))
            plan += [(g, cols, groups[g]) for g in order]
        else:
            plan.append((args.get("sheet_name") or title or "Data", cols, rows))
    if not plan or not any(rows for _, _, rows in plan):
        raise tasks.ScopeError("There are no rows to put in the Excel file.")
    plan = [(name, cols, _sorted(rows, cols, sort_by, desc) if sort_by else rows) for name, cols, rows in plan]
    total = sum(len(r) for _, _, r in plan)
    if total > MAX_ROWS * 2:
        raise tasks.ScopeError("Too many rows for one file.")
    title = title or "Alcove report"
    data = build(title, plan, prepared_for=f"{scope.me.get('name', '')} ({scope.me.get('emp_code', '')})")
    fname = _file_name(args.get("file_name") or title)
    files.append((data, fname, XLSX_MIME))
    return {"ok": True, "file_name": fname, "size_bytes": len(data),
            "sheets": [{"name": name, "rows": len(rows)} for name, _, rows in plan],
            **({"sorted_by": sort_by} if sort_by else {}),
            "note": "The Excel file goes out with your reply; say so briefly."}


_SORT = {"description": "Column name to sort by (alphabetical for text, numeric for numbers), or a list of "
                        "names / {column, descending, as: auto|text|number} for several keys.",
         "anyOf": [{"type": "string"}, {"type": "array", "items": {"anyOf": [
             {"type": "string"}, {"type": "object", "properties": {
                 "column": {"type": "string"}, "descending": {"type": "boolean"},
                 "as": {"type": "string", "enum": ["auto", "text", "number"]}}, "required": ["column"]}]}}]}
_ROWS = {"type": "array", "description": "Rows: arrays in column order, or objects keyed by column name.",
         "items": {"anyOf": [{"type": "array"}, {"type": "object"}]}}
TOOLS = [
    {"name": "export_excel", "who": "all",
     "description": "Make a styled Excel (.xlsx) file from data already fetched in this conversation and send "
                    "it with the reply. Give columns + rows, or use_last_table=true right after an insight_* "
                    "tool, or several sheets. sort_by sorts (A-Z for text, numeric for numbers); group_by puts "
                    "each value of that column on its own sheet (plus an 'All' sheet unless "
                    "summary_sheet=false).",
     "input_schema": {"type": "object", "properties": {
         "title": {"type": "string"}, "file_name": {"type": "string"},
         "columns": {"type": "array", "items": {"type": "string"}}, "rows": _ROWS,
         "use_last_table": {"type": "boolean"},
         "sheets": {"type": "array", "description": "Several tables, one sheet each.", "items": {
             "type": "object", "properties": {"name": {"type": "string"},
                                              "columns": {"type": "array", "items": {"type": "string"}},
                                              "rows": _ROWS}, "required": ["name", "rows"]}},
         "sort_by": _SORT, "descending": {"type": "boolean"},
         "group_by": {"type": "string", "description": "Column whose values become separate sheets."},
         "summary_sheet": {"type": "boolean"}, "sheet_name": {"type": "string"}},
         "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "export_excel":
        return export(scope, args, state)
    raise tasks.ScopeError("Unknown tool.")


ACTIONS = {}
JOBS = []
