"""
Who may see what: the EM Report's own rules (New Intrasite V2/APP.py,
_quality_visible_scope + PC_DIRECTORS / PC_DIRECTOR_EAS), plus the owner's
full-data list.

  FULL ACCESS  FULL_ACCESS_CODES (default: AR000623, AR000773, AR002251,
               AR002252, AR000979, AR002219, AR001982, AR002183 Pamela Nath)
               and ADMIN_PHONES: every employee, and every data source: the
               free-form tools over alcove_mcp_server (all intrasite schemas
               incl. logging and sales booking) and the HighRise ERP.
  EVERYONE ELSE  themselves, plus
     - as HOD: everyone whose HOD_ID is them (their team);
     - as reporting doer: everyone whose Reporting_DOER_id is them (their doers);
     - as a director (PC_DIRECTORS): every code they hold, and the doers of each;
     - as an EA/PA (PC_DIRECTOR_EAS): their director(s), and the directors' doers.
    One level, exactly like the EM Report. These people get the fixed,
    scoped tools only: their tasks, EM score, FMS pending. Never logging or
    sales booking, which only the free-form tools can reach.

A phone number not found in Employee_Master is ignored (bot.py).
"""

import config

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


def is_full_access(codes, phone_digits=""):
    return bool(set(codes) & config.FULL_ACCESS_CODES) or phone_digits in config.ADMIN_PHONES


def role_label(scope):
    if scope.all_access:
        return "full access (all employees, all data)"
    parts = []
    if scope.is_hod:
        parts.append("HOD (team)")
    if scope.is_rdoer:
        parts.append("reporting doer (their doers)")
    if scope.is_director:
        parts.append("director")
    if scope.is_ea:
        parts.append("EA (director's team)")
    return ", ".join(parts) or "own tasks only"
