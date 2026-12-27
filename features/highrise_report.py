"""
HighRise workflow reports for full access (owner, 27-Dec-2026: "Link with MCP for
Reports" -> both). The bot asks the MCP server's report tools
(highrise_workflow_pending / _summary / _activity, built from highrise_reports.py
which both repositories share) and, when the MCP server cannot be reached, runs
the same fixed SELECT itself through highrise_direct (read-only, rolled back).

Who: full access (directors, EAs, the named three) -- these reports cover every
person's pending items. Each person's own inbox stays with highrise_workflow.
"""

import logging

import highrise_direct
import highrise_reports
import tasks

log = logging.getLogger("highrise_report")

NAME = "highrise_report"
MAX_REPLY_ROWS = 60
PROMPT = ("- HighRise workflow reports (full access): 'how many WOs pending in HighRise', 'who is sitting on "
          "approvals', 'bills pending more than a week', 'who approved what this month' -> highrise_workflow_report "
          "(report summary with group_by workflow / person / project / level; pending with filters; activity with "
          "days). Ageing buckets are 0-2, 3-7, 8-30 and over 30 days. Name the source only if asked.")

TOOLS = [{
    "name": "highrise_workflow_report",
    "description": "HighRise ERP workflow reports across everyone: summary (pending counts by workflow / person / "
                   "project / level with ageing), pending (items waiting, oldest first, with filters) or activity "
                   "(approved / sent back / closed per person in the last N days, average hours to act).",
    "input_schema": {"type": "object", "properties": {
        "report": {"type": "string", "enum": ["summary", "pending", "activity"]},
        "group_by": {"type": "string", "enum": ["workflow", "person", "project", "level"]},
        "workflow": {"type": "string", "description": "e.g. WO, PO, Req, Supply Bill, Service Bill"},
        "project": {"type": "string"},
        "waiting_for": {"type": "string", "description": "HighRise user or level name (summary / pending)"},
        "min_days": {"type": "integer", "description": "pending: waiting at least this many days"},
        "days": {"type": "integer", "description": "activity: look back this many days (default 30)"},
        "person": {"type": "string", "description": "activity: HighRise user name"}},
        "required": ["report"]},
    "who": "full",
}]

_ARGS = {"summary": ("group_by", "workflow", "project", "waiting_for"),
         "pending": ("workflow", "project", "waiting_for", "min_days"),
         "activity": ("days", "workflow", "project", "person")}


def _rows(out):
    rows, cols = out.get("rows") or [], out.get("columns") or []
    if rows and isinstance(rows[0], list):
        rows = [dict(zip(cols, r)) for r in rows]
    return rows, bool(out.get("truncated"))


def fetch(report, args):
    """(rows, truncated, source). MCP first; the same SQL directly if MCP fails."""
    kw = {k: args[k] for k in _ARGS[report] if args.get(k) not in (None, "")}
    tool = "highrise_workflow_" + report
    try:
        import mcp_client           # raises MCPError when no token / not connected
        out = mcp_client.call_tool(tool, dict(kw, **({"limit": 200} if report == "pending" else {})))
        if isinstance(out, dict) and "rows" in out:
            rows, trunc = _rows(out)
            return rows, trunc, "mcp"
        log.warning("unexpected MCP reply for %s: %s", tool, str(out)[:200])
    except Exception as exc:  # noqa: BLE001 - fall back to the direct read
        log.warning("MCP %s failed, reading HighRise directly: %s", tool, str(exc)[:200])
    if not highrise_direct.configured():
        raise tasks.ScopeError("HighRise reports are not reachable just now (neither MCP nor the direct link).")
    try:
        sql, _ = highrise_reports.REPORTS[tool](**kw)
    except highrise_reports.ReportError as exc:
        raise tasks.ScopeError(str(exc)) from None
    rows = highrise_direct.rows(sql, highrise_reports.DATABASE, limit=500)
    return rows, len(rows) >= 500, "direct"


def run(scope, phone, name, args, state):
    report = (args.get("report") or "summary").lower()
    if report not in _ARGS:
        raise tasks.ScopeError("Report must be summary, pending or activity.")
    rows, truncated, source = fetch(report, args)
    out = {"report": report, "rows": rows[:MAX_REPLY_ROWS], "row_count": len(rows),
           "more_rows": truncated or len(rows) > MAX_REPLY_ROWS, "source": source}
    if report == "summary":
        out["total_pending"] = sum(int(r.get("pending") or 0) for r in rows)
    return out
