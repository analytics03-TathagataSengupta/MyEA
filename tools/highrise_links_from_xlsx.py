"""Rebuild highrise_links.csv from the reviewed mapping sheet.

    python3 tools/highrise_links_from_xlsx.py ~/Desktop/HighRise_User_to_Employee_Mapping_27Dec2026.xlsx

Takes every row whose column J ("CONFIRMED Emp_Code") holds one employee code;
rows left blank are not linked (they cannot act from WhatsApp). Rows whose note
starts with "owner" in the current file are always kept (e.g. the three
full-access people linked to Administrator).
"""
import csv
import os
import re
import sys

from openpyxl import load_workbook

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(HERE, "highrise_links.csv")
CODE = re.compile(r"^[A-Z]{2}\d{6}$")


def main(path):
    ws = load_workbook(path, read_only=True)["HighRise users"]
    rows = list(ws.iter_rows(values_only=True))
    hdr = [str(h or "") for h in rows[0]]
    iu, iid, ij = hdr.index("HighRise User"), hdr.index("HighRise User Id"), \
        next(i for i, h in enumerate(hdr) if h.startswith("CONFIRMED Emp_Code"))
    out, bad = {}, []          # key (user id, emp code): one HighRise user may serve several people
    for r in rows[1:]:
        code = str(r[ij] or "").strip().upper()
        if not code:
            continue
        if not CODE.match(code):
            bad.append((r[iu], code))
            continue
        out[(int(r[iid]), code)] = (str(r[iu]).strip(), code, "from review sheet")
    if os.path.exists(OUT):
        for r in csv.DictReader(open(OUT)):
            if (r.get("note") or "").startswith("owner"):
                out[(int(r["highrise_user_id"]), r["emp_code"])] = (r["highrise_user"], r["emp_code"], r["note"])
    with open(OUT, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["highrise_user_id", "highrise_user", "emp_code", "note"])
        for key in sorted(out):
            w.writerow([key[0], *out[key]])
    print(f"{len(out)} links written to {OUT}")
    for u, c in bad:
        print(f"  skipped {u}: '{c}' is not one employee code")


if __name__ == "__main__":
    main(os.path.expanduser(sys.argv[1]))
