"""
HighRise workflow reports: fixed read-only SQL (owner, 27-Dec-2026: "Link with
MCP for Reports" -> both: report tools on the MCP server, and the bot uses them).

THIS FILE IS MIRRORED, byte for byte, in two repositories:
  together-we-can/alcove_mcp_server/highrise_reports.py   (MCP tools highrise_workflow_*)
  Executive_Assistant/highrise_reports.py                 (the bot's fallback when MCP is down)
Change both together.

Each builder returns (sql, tables): one SELECT (or WITH ... SELECT) with every
user value reduced to digits or [A-Za-z0-9 ._-] before it is placed in a LIKE,
and the (database, schema, table) list it reads so the MCP server can check
the caller's role against each table. No rates, no contact details: workflow
item, project, document no, party / item text, level, people (HighRise user
names), dates and remarks -- what a workflow ageing report is about.

The HighRise workflow engine (H2KAdmin): an item is a token; each step is a
Token_Transaction row; the latest row of a token with Status 0 (pending) or 3
(returned) is where the item waits -- for ToCat_Id (a user category) or for
to_userid when one person was chosen. Processed rows carry Status 1 approved,
2 sent back, 4 closed, Processed_by and Process_Date.
"""

import re

DATABASE = "H2KAdmin"        # the connection database; other databases are named in full
TABLES = [("H2KAdmin", "dbo", "Token_Transaction"), ("H2KAdmin", "dbo", "Token_Types"),
          ("H2KAdmin", "dbo", "User_Category"), ("H2KAdmin", "dbo", "Users"),
          ("HighriseEngineering", "dbo", "Project")]
GROUPS = {"workflow": "workflow", "person": "waiting_for", "project": "project", "level": "level"}
MAX_ROWS = 1000


class ReportError(ValueError):
    pass


def _words(text, n=3):
    return [w for w in re.sub(r"[^A-Za-z0-9 ._-]", " ", str(text or "")).split() if len(w) >= 2][:n]


def _int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


_BASE = """
    FROM H2KAdmin.dbo.Token_Transaction tt
    LEFT JOIN H2KAdmin.dbo.Token_Types ty ON ty.TokenType_id = tt.TokenType_ID
    LEFT JOIN H2KAdmin.dbo.User_Category tc ON tc.Cat_Id = tt.ToCat_Id
    LEFT JOIN H2KAdmin.dbo.Users tu ON tu.USER_Id = tt.to_userid
    LEFT JOIN H2KAdmin.dbo.Users fu ON fu.USER_Id = tt.FromUser_Id
    LEFT JOIN HighriseEngineering.dbo.Project p ON p.ProjNo = tt.Project_id
   WHERE tt.Status IN (0, 3)
     AND NOT EXISTS (SELECT 1 FROM H2KAdmin.dbo.Token_Transaction t2
                      WHERE t2.Token_id = tt.Token_id AND t2.Transaction_id > tt.Transaction_id)"""


def _filters(workflow="", project="", waiting_for="", min_days=0, max_age_days=365):
    w = [f"tt.TDate >= DATEADD(day, -{_int(max_age_days, 1, 3650, 365)}, GETDATE())"]
    for x in _words(workflow):
        w.append(f"ty.TokenType_Name LIKE '%{x}%'")
    for x in _words(project):
        w.append(f"p.ProjNm LIKE '%{x}%'")
    for x in _words(waiting_for, 2):
        w.append(f"(tu.User_Name LIKE '%{x}%' OR (ISNULL(tt.to_userid, 0) = 0 AND tc.Cat_Name LIKE '%{x}%'))")
    d = _int(min_days, 0, 3650, 0)
    if d:
        w.append(f"DATEDIFF(day, tt.TDate, GETDATE()) >= {d}")
    return "".join(f"\n     AND {x}" for x in w)


def pending(workflow="", project="", waiting_for="", min_days=0, max_age_days=365, limit=200):
    """Items waiting in the workflow, oldest first."""
    n = _int(limit, 1, MAX_ROWS, 200)
    sql = f"""SELECT TOP {n}
       tt.Transaction_id AS item_id,
       LTRIM(RTRIM(ty.TokenType_Name)) AS workflow,
       LTRIM(RTRIM(p.ProjNm)) AS project,
       LTRIM(RTRIM(tt.Display_SrNo)) AS doc_no,
       LTRIM(RTRIM(tt.Display_Name)) AS party_or_item,
       LTRIM(RTRIM(tt.Token_Description)) AS description,
       LTRIM(RTRIM(tc.Cat_Name)) AS level,
       ISNULL(LTRIM(RTRIM(tu.User_Name)), '') AS waiting_for_user,
       LTRIM(RTRIM(fu.User_Name)) AS sent_by,
       CASE tt.Status WHEN 3 THEN 'returned' ELSE 'pending' END AS status,
       tt.TDate AS waiting_since,
       DATEDIFF(day, tt.TDate, GETDATE()) AS days_waiting,
       LTRIM(RTRIM(tt.Remark)) AS last_remark{_BASE}{_filters(workflow, project, waiting_for, min_days, max_age_days)}
 ORDER BY tt.TDate ASC"""
    return sql, TABLES


def summary(group_by="workflow", workflow="", project="", waiting_for="", max_age_days=365):
    """Pending items counted by workflow / person / project / level, with ageing buckets."""
    g = (group_by or "workflow").strip().lower()
    if g not in GROUPS:
        raise ReportError("group_by must be one of: " + ", ".join(GROUPS))
    key = {"workflow": "LTRIM(RTRIM(ty.TokenType_Name))",
           "person": "CASE WHEN ISNULL(tt.to_userid, 0) <> 0 THEN LTRIM(RTRIM(tu.User_Name)) "
                     "ELSE '(any of) ' + LTRIM(RTRIM(tc.Cat_Name)) END",
           "project": "LTRIM(RTRIM(p.ProjNm))",
           "level": "LTRIM(RTRIM(tc.Cat_Name))"}[g]
    sql = f"""WITH pend AS (
  SELECT {key} AS grp, DATEDIFF(day, tt.TDate, GETDATE()) AS d{_BASE}{_filters(workflow, project, waiting_for, 0, max_age_days)})
SELECT ISNULL(grp, '(none)') AS {GROUPS[g]},
       COUNT(*) AS pending,
       SUM(CASE WHEN d <= 2 THEN 1 ELSE 0 END) AS days_0_2,
       SUM(CASE WHEN d BETWEEN 3 AND 7 THEN 1 ELSE 0 END) AS days_3_7,
       SUM(CASE WHEN d BETWEEN 8 AND 30 THEN 1 ELSE 0 END) AS days_8_30,
       SUM(CASE WHEN d > 30 THEN 1 ELSE 0 END) AS days_over_30,
       MAX(d) AS oldest_days
  FROM pend GROUP BY grp ORDER BY COUNT(*) DESC"""
    return sql, TABLES


def activity(days=30, workflow="", project="", person=""):
    """What was approved / sent back / closed in the last N days, by person and workflow,
    with the average hours an item waited for them."""
    n = _int(days, 1, 365, 30)
    w = [f"tt.Process_Date >= DATEADD(day, -{n}, GETDATE())", "tt.Status IN (1, 2, 4)",
         "ISNULL(tt.Processed_by, 0) <> 0"]
    for x in _words(workflow):
        w.append(f"ty.TokenType_Name LIKE '%{x}%'")
    for x in _words(project):
        w.append(f"p.ProjNm LIKE '%{x}%'")
    for x in _words(person, 2):
        w.append(f"pu.User_Name LIKE '%{x}%'")
    sql = f"""SELECT LTRIM(RTRIM(pu.User_Name)) AS person,
       LTRIM(RTRIM(ty.TokenType_Name)) AS workflow,
       SUM(CASE WHEN tt.Status = 1 THEN 1 ELSE 0 END) AS approved,
       SUM(CASE WHEN tt.Status = 2 THEN 1 ELSE 0 END) AS sent_back,
       SUM(CASE WHEN tt.Status = 4 THEN 1 ELSE 0 END) AS closed,
       AVG(DATEDIFF(hour, tt.TDate, tt.Process_Date)) AS avg_hours_to_act,
       MAX(tt.Process_Date) AS last_action
  FROM H2KAdmin.dbo.Token_Transaction tt
  LEFT JOIN H2KAdmin.dbo.Token_Types ty ON ty.TokenType_id = tt.TokenType_ID
  LEFT JOIN H2KAdmin.dbo.Users pu ON pu.USER_Id = tt.Processed_by
  LEFT JOIN HighriseEngineering.dbo.Project p ON p.ProjNo = tt.Project_id
 WHERE {' AND '.join(w)}
 GROUP BY pu.User_Name, ty.TokenType_Name
 ORDER BY COUNT(*) DESC"""
    return sql, [t for t in TABLES if t[2] != "User_Category"]


REPORTS = {"highrise_workflow_pending": pending, "highrise_workflow_summary": summary,
           "highrise_workflow_activity": activity}
