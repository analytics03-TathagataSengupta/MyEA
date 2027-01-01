"""
Who may see what (owner, 24-Dec-2026; tiers changed 01-Jan-2027):

  FULL ACCESS  every director (PC_DIRECTORS) and EA (PC_DIRECTOR_EAS), plus
               FULL_ACCESS_CODES (Tathagata Sengupta AR002251, Santanu
               Bhattacharya AR000063, Swattik Chatterjee AR002252) and ADMIN_PHONES: all data of everyone,
               personal fields included; view and edit everywhere.
  HOD          their own data, plus their team's (everyone whose HOD_ID is
               them): tasks, EM score, FMS pending. No personal fields.
  PC           PC_CODES (owner, 01-Jan-2027): Process Coordinators Sangita Ghosh
               AR001982, Priyanka Shaw AR002219, plus Subrata Das AR000623 and Sagar
               Das AR000773: all TWC, BWMS and HighRise
               ERP data and tasks; editable in TWC / BWMS / other portals like full
               access, but HighRise is VIEW ONLY (no HighRise action or entry);
               other people's personal fields are blanked and HR / chat data is
               closed; their own record is open.
  HR           (Department "HR Dept"): their own data (and team, as HOD), plus
               every employee's record with personal fields (employee_record).
  EVERYONE ELSE  their own data only. No personal fields.

A phone number not found in Employee_Master is ignored (bot.py).
"""

import re

import config

# HR staff (Employee_Master.Department, e.g. "HR Dept"): personal data of every
# employee through employee_record; their own tasks otherwise (owner, 24-Dec-2026).
HR_DEPT = re.compile(r"^\s*(HR\b|HUMAN\s+RESOURCE)", re.I)

# Business-supplied mappings, copied from New Intrasite V2/APP.py
# (PC_DIRECTORS ~line 30603, PC_DIRECTOR_EAS ~line 30620, 29 Oct 2026).
# Keep in step with that file when a director or EA changes.
PC_DIRECTORS = {
    "AR000046": "Amar Nath Shroff",
    "AR000049": "Ajay Kumar Shroff", "AR000148": "Ajay Kumar Shroff",
    "AR000582": "Ajay Kumar Shroff", "AR000915": "Ajay Kumar Shroff",
    "AR000145": "Saurabh Baid", "AR001534": "Saurabh Baid",
    "AR000146": "Shraddha Baid", "AR001649": "Shraddha Baid",
    "AR000147": "Archana Shroff", "AR000734": "Archana Shroff",
    "AR000166": "Yashaswi Shroff", "AR000975": "Yashaswi Shroff",
    "AR000979": "Yashaswi Shroff",
    "AR000984": "Aakriti Shroff",
}
PC_DIRECTOR_EAS = {
    "AR001475": ("AR001534", "AR000146"),   # Heena Khan → Saurabh Baid, Shraddha Baid
    "AR001738": ("AR000147",),              # Amrita Mohanty → Archana Shroff
    "AR002183": ("AR000979",),              # Pamela Nath Dutta → Yashaswi Shroff
    "AR002244": ("AR000984",),              # Divya Iyer → Aakriti Shroff
    "AR002267": ("AR000582",),              # Jhuma Saha → Ajay Kumar Shroff
    "AR002266": ("AR000582",),              # Jhuma Saha (her other code)
}


def director_codes(code):
    """Every code of the director(s) whose view `code` gets: a director's own
    codes, or an EA's director(s)' codes. Empty for anyone else."""
    me = (code or "").upper()
    targets = [me] if me in PC_DIRECTORS else list(PC_DIRECTOR_EAS.get(me, ()))
    out = set()
    for t in targets:
        name = PC_DIRECTORS.get(t)
        out |= {c for c, n in PC_DIRECTORS.items() if n == name} if name else {t}
    return out


# Always full access, whatever FULL_ACCESS_CODES says in the deployed env
# (owner, 01-Jan-2027: Tathagata Sengupta, Santanu Bhattacharya, Swattik Chatterjee).
NAMED_FULL = {"AR002251", "AR000063", "AR002252"}

# Always in the PC tier, whatever PC_CODES says in the deployed env (owner, 01-Jan-2027).
NAMED_PC = {"AR001982", "AR002219", "AR000623", "AR000773"}


# Any active employee whose Designation names a Director, Executive Assistant or
# Personal Assistant is full access too (owner, 24-Dec-2026: "All Director and EA
# should be full access doers"), so a new director or EA needs no code change.
_DESIG = {"at": 0.0, "codes": set()}
_DESIG_SQL = ("SELECT UPPER(TRIM(Emp_Code)) AS c FROM alcovedb_2024.Employee_Master "
              "WHERE UPPER(TRIM(COALESCE(STATUS,''))) <> 'INACTIVE' AND (Designation LIKE '%Director%' "
              "OR Designation LIKE '%Executive Assistant%' OR Designation LIKE '%Personal Assistant%')")


def designated_codes():
    """Active Directors / EAs / PAs by Designation; 10-minute cache. On a lookup
    failure the last good list is kept (the fixed lists still apply)."""
    import time
    if time.time() - _DESIG["at"] < 600:
        return _DESIG["codes"]
    try:
        import tasks
        rows = tasks._q(_DESIG_SQL, limit=500)
        _DESIG["codes"] = {str(r.get("c") or "") for r in rows if r.get("c")}
        _DESIG["at"] = time.time()
    except Exception:  # noqa: BLE001
        _DESIG["at"] = time.time() - 540          # retry in a minute
    return _DESIG["codes"]


def full_access_codes():
    """Directors, their EAs, the named few and FULL_ACCESS_CODES."""
    return (NAMED_FULL | set(config.FULL_ACCESS_CODES) | set(PC_DIRECTORS) | set(PC_DIRECTOR_EAS)
            | designated_codes())


def is_pc(codes):
    return bool({c.upper() for c in codes} & (config.PC_CODES | NAMED_PC))


# Personal fields (employee personal data): blanked for PCs in every query result.
PERSONAL_COL = re.compile(
    r"birth|(^|_)dob($|_)|contact_?number|whatsapp|personal|aadha|pan_?(card|no|number)|(^|_)pan$|"
    r"(^|_)uan($|_)|(^|_)esi|bank|ifsc|(^|_)acc(ount)?_?(no|number)|salary|(^|_)ctc|gross_?(pay|salary)|"
    r"net_?pay|address|emergency|nominee|blood|father|mother|spouse|husband|wife|marital|religion|caste|"
    r"passport|voter|driving_?lic|kyc|guardian|family|children", re.I)
# Schemas / databases with HR or private-chat data: closed to PCs.
PERSONAL_DB = re.compile(r"\b(hrms|h2khr|alcove_chat\w*|form_12bb)\b", re.I)


def is_full_access(codes, phone_digits=""):
    return bool({c.upper() for c in codes} & full_access_codes()) or phone_digits in config.ADMIN_PHONES


def role_label(scope):
    if scope.all_access and not getattr(scope, "personal_all", True):
        return "Process Coordinator (all TWC, BWMS and ERP data; personal fields only their own)"
    if scope.all_access:
        return "full access (all employees, all data)"
    parts = []
    if scope.is_hod:
        parts.append("HOD (own data and their team's, no personal fields)")
    if getattr(scope, "is_hr", False):
        parts.append("HR (every employee's personal record via employee_record)")
    return ", ".join(parts) or "own data only (no personal fields)"
