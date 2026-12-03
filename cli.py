"""
Admin commands.

  python cli.py check                  settings, gateway, data sources
  python cli.py schema                 confirm every column the bot reads exists
  python cli.py whois 9198xxxxxxxx     who a number resolves to, and their scope
  python cli.py ask 9198xxxxxxxx "aaj ka pending kya hai"   answer without sending
"""

import sys

import config
import db_direct
import mcp_client
import tasks
import whatsapp

COLUMNS = {
    ("alcovedb_2024", "Employee_Master"): ["Emp_Code", "Person_Accountable", "Designation", "Department",
                                           "HOD_ID", "Reporting_DOER_id", "STATUS", "Whatsapp", "Contact_number"],
    ("alcove_checklist", "checklist_data"): ["id", "EMP_ID", "task_name", "frequency", "dates",
                                             "actual_date", "Action", "Delay"],
    ("alcovedb_2024", "delegation_tasks"): ["id", "task_id", "emp_code", "task_name", "status",
                                            "first_complete_date", "second_complete_date",
                                            "third_complete_date", "final_complete_date"],
    ("alcovedb_2024", "support_tickets"): ["id", "solver_emp_code", "task_name", "status", "complete_date",
                                           "new_complete_date", "extension_count", "actual_time", "action_time"],
}


def check():
    for p in config.problems():
        print("  !", p)
    try:
        print("  WhatsApp:", whatsapp.number_status() if config.WA_TOKEN else "no WA_TOKEN")
    except Exception as exc:  # noqa: BLE001
        print("  WhatsApp: error", exc)
    print("  MySQL:", db_direct.ping())
    print("  MCP:", mcp_client.connection() or "not connected (dashboard → Connect)")
    print("  Answers come from:", tasks.data_source_label())


def schema():
    bad = 0
    for (db, table), cols in COLUMNS.items():
        rows = tasks._q(f"SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                        f"WHERE TABLE_SCHEMA = '{db}' AND TABLE_NAME = '{table}'", limit=500) \
            if tasks.data_source_label().startswith("MySQL") else None
        if rows is None:
            out = mcp_client.call_tool("describe_table", {"database": db, "table": table})
            have = {c.get("name") or c.get("column") or c.get("COLUMN_NAME")
                    for c in (out.get("columns") if isinstance(out, dict) else []) or []}
        else:
            have = {r["COLUMN_NAME"] for r in rows}
        missing = [c for c in cols if c.lower() not in {h.lower() for h in have if h}]
        bad += bool(missing)
        print(f"  {db}.{table}: {'OK' if not missing else 'MISSING ' + ', '.join(missing)}")
    return bad


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "check"
    if cmd == "check":
        check()
    elif cmd == "schema":
        sys.exit(1 if schema() else 0)
    elif cmd == "whois" and len(argv) > 2:
        p = tasks.identify(argv[2])
        print(p)
        if p and not p.get("ambiguous"):
            s = tasks.scope_for(p, argv[2])
            print(f"  may see {len(s.codes)} people{' (admin: anyone)' if s.all_access else ''}")
    elif cmd == "ask" and len(argv) > 3:
        import bot
        person, ans = bot.simulate(argv[2], " ".join(argv[3:]))
        print("asker:", person)
        if ans:
            print("silent:" if ans.silent else f"[{ans.language}]", ans.reason if ans.silent else ans.text)
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
