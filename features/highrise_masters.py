"""
HighRise masters from WhatsApp (owner, 27-Dec-2026 "do"): ADD a material to the
Material Library and ADD a supplier. Nothing is edited or deleted from WhatsApp.

Study (27-Dec-2026, last 180 days of HighRise's own audit trail):
  * Material Library (Engineering menu 53, MasterLibrary/MaterialLibrary.aspx,
    HighriseEngineering.dbo.SP_MATERIALLIB_INSERT): 486 adds (manoj 342,
    administrator 87, gobindo.bhowmick 57), 712 edits, 23 deletes. Two Alcove
    libraries: 64 Standard Library Alcove and 65 Alcove Library, each with its
    own units (Unit_LIB.Lib_no). Every item added had a rate (Price_Basic + GST
    from its tax scheme = Price), a category (Material_Categories type 1) and
    nearly all an HSN (type 3); in library 65 most sit under a group (a parent
    row with Lib_childpresent 1). The procedure has NO duplicate check (the same
    name was added twice on 26-Dec) -- so the bot searches similar names first,
    refuses the same name in the same library and lists look-alikes.
  * Supplier Master (Purchase menu 68, SupplierMaster.aspx,
    HighrisePurchase.dbo.SP_Supplier_InsertUpdate): 54 adds (sourav.dutta 51),
    408 edits. GSTIN lives per state in Statewise_RegNos (the procedure's own
    duplicate-GSTIN check is commented out), PAN in Supplier.itno, bank details
    only in Accounts ledgers (V_Supplier_BankDetail). No approval workflow for
    either master (no workflow token type); a supplier's own status (Unapproved
    / Regular / On Trial / Suspended / Black Listed / Inactive) is the control.
  * Not built: supplier / contractor EDITS (legal and bank details; HighRise
    gates legal edits with process rights 538 / 539), contractor add
    (HighriseContracting.dbo.SP_Contractor_InsertUpdate, 50 adds by one user),
    units and categories (rare, structural), project master
    (SP_Web_PROJECT_INSERTUPDATE, 49 parameters, WBS / estimates; 12 adds in 180
    days, all by administrator on one day) -- these stay on the website.

Who may add: an employee linked to a HighRise user (highrise_links.csv; an EA
acts as their Director's user) whose user holds the web page right (AdminTool
User_Rights Right_Type = module, Right_Id = menu; Administrator has all), and,
for a material, the material-category right (Right_Type 3). Everything is shown
first and saved only on YES; on YES the link, rights and duplicates are checked
again. A supplier added here is always "Unapproved": the purchase team
completes MSME / legal / bank details and approves it on the website. The bot
never reads, shows or writes bank details, and never shows a PAN.
"""

import decimal
import os
import re

import features
import highrise_direct
import highrise_writes_masters as W
import tasks
from features import highrise_indent as hi
from features import highrise_workflow as hw

NAME = "highrise_masters"
ENG, PUR = "HighriseEngineering", "HighrisePurchase"
MATERIAL_PAGE = (103, 53)            # Engineering - Material Library
SUPPLIER_PAGE = (104, 68)            # Purchase - Supplier Master
# Plain CGST + SGST input schemes (no reverse charge, no fixed amount) -- the ones items are added with;
# rates are read from HighRise each time. Anything else: the website.
TAX_SCHEMES = (5, 53, 7, 54, 6, 56, 8, 57, 10, 63)
MAX_LIST = 25
SUPPLIER_STATUS = {0: "Unapproved", 1: "Regular", 2: "On Trial", 3: "Suspended", 4: "Black Listed", 5: "Inactive"}
BLOCKED_STATUS = (3, 4)

# Owner decision pending (27-Dec-2026): adding vendors is a fraud entry point, so supplier ADD is off until
# the owner says yes (HIGHRISE_SUPPLIER_ADD=1 in .env). Supplier search stays on.
SUPPLIER_ADD = os.environ.get("HIGHRISE_SUPPLIER_ADD", "") == "1"


def _supplier_add_allowed(scope):
    return SUPPLIER_ADD and bool(hw.identities(scope))


PROMPT = ("- HighRise material library (add a new material; needs the Material Library right in HighRise): first "
          "highrise_material_search with the name words to see if it already exists (use the existing one if so); "
          "then highrise_material_options (library 64 / 65, words for unit, category, HSN, group) for the ids and "
          "tax schemes; then highrise_prepare_material (library_id, name, unit_id, category_id, hsn_id, group_id, "
          "basic_rate before GST, tax_scheme_id, specification). Never guess ids. YES first.\n"
          "- HighRise supplier: highrise_supplier_search (name or GSTIN). Adding a supplier from WhatsApp is only "
          "possible when highrise_prepare_supplier is offered (name, address, gstin, contact_person, mobile, phone, "
          "email, category_ids; saved as Unapproved); otherwise say new suppliers are added on the website. "
          "Never ask for or accept bank account / IFSC details on WhatsApp; editing suppliers, contractors, "
          "units, categories and projects is done on the HighRise website. YES first.")


def _q(sql, db=ENG, limit=60):
    return highrise_direct.rows(sql, db, limit=limit)


def _words(text, n=4):
    return [w for w in re.sub(r"[^A-Za-z0-9 ]", " ", str(text or "")).split() if len(w) >= 2][:n]


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _clean(text, n):
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))).strip()[:n]


def _int(v, what):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise tasks.ScopeError(f"Which {what}? List the ids first.") from None


def _user_sql(user):
    return re.sub(r"[^A-Za-z0-9._ -]", "", str(user))[:30]


# ── who ─────────────────────────────────────────────────────────────────────
def _maker(scope, page, what):
    me = hi._actor(scope)
    if not hi.has_page(me["user"], page):
        raise tasks.ScopeError(f"HighRise user {me['user']} does not have the {what} right in HighRise; ask the "
                               "HighRise admin, or add it on the website.")
    return me


def _has_category(user, mcat_id):
    """The material-category right (AdminTool Right_Type 3), as the web category lists use."""
    u = _user_sql(user)
    if u.lower() == "administrator":
        return True
    return bool(_q(f"""SELECT TOP 1 1 ok FROM AdminTool.dbo.aspnet_Users AU
                         JOIN AdminTool.dbo.aspnet_UsersInRoles AR ON AR.UserId = AU.UserId
                         JOIN AdminTool.dbo.User_Rights UR ON UR.RoleId = AR.RoleId AND UR.Right_Type = 3
                              AND UR.Right_Id = {int(mcat_id)} AND UR.[Right] = 1
                        WHERE LTRIM(RTRIM(AU.UserName)) = '{u}'""", db="AdminTool", limit=1))


def _who(me):
    return me["user"] + (f" for {me['for']}" if me["for"] else "")


def _tag(params, me):
    return (f"[WhatsApp: {params.get('by') or ''} {params.get('code') or ''}"
            + (f" for {me['for']}" if me["for"] else "") + "]")


def _host(params):
    return ("WhatsApp " + str(params.get("code") or "")).strip()[:50]


def _me(params, actor):
    scope = tasks.Scope(actor, [actor.get("emp_code")]) if isinstance(actor, dict) else None
    return next((i for i in (hw.identities(scope) if scope else []) if i["uid"] == int(params.get("uid") or 0)), None)


# ── material reads ──────────────────────────────────────────────────────────
def _libraries():
    return {int(r["Lib_No"]): r["Lib_Name"] for r in
            _q(f"""SELECT Lib_No, LTRIM(RTRIM(Lib_Name)) Lib_Name FROM HighriseEngineering.dbo.Library_File
                    WHERE GUID = 504 AND Lib_No IN ({','.join(str(x) for x in W.LIBRARIES)})""")}


def _score(col, words):
    return " + ".join(f"CASE WHEN {col} LIKE '%{w}%' THEN 1 ELSE 0 END" for w in words)


def _need(words):
    """Words that must match for a look-alike: all of 1-2, else at least half (rounded up), at least 2."""
    return len(words) if len(words) <= 2 else max(2, (len(words) + 1) // 2)


def _similar_materials(name, lib_no=0, limit=MAX_LIST):
    """Materials sharing most of the name's words, best matches first, in Alcove's libraries."""
    words = _words(name, 6)
    if not words:
        return []
    libs = f"= {int(lib_no)}" if lib_no else f"IN ({','.join(str(x) for x in W.LIBRARIES)})"
    return _q(f"""SELECT TOP {int(limit)} * FROM (
                    SELECT M.Material_No, M.Lib_No, LTRIM(RTRIM(M.Material_Name)) Material_Name,
                           LTRIM(RTRIM(U.Unit_Name)) Unit, LTRIM(RTRIM(C.MCat_Name)) Category,
                           LTRIM(RTRIM(G.Material_Name)) Grp, {_score('M.Material_Name', words)} Score
                      FROM HighriseEngineering.dbo.Material_Lib M
                      LEFT JOIN HighriseEngineering.dbo.Unit_LIB U ON U.Unit_No = M.Unit_Technical
                      LEFT JOIN HighriseEngineering.dbo.Material_Categories C ON C.MCat_Id = M.MCat1_Id
                      LEFT JOIN HighriseEngineering.dbo.Material_Lib G ON G.Material_No = M.Type_No AND M.Type_No > 0
                     WHERE M.Lib_No {libs} AND ISNULL(M.Lib_childpresent, 0) = 0) X
                   WHERE X.Score >= {_need(words)}
                   ORDER BY X.Score DESC, CASE WHEN X.Material_Name LIKE '%Not to Use%' THEN 1 ELSE 0 END,
                            X.Material_Name""", limit=limit)


def _show_material(r, libs=None):
    d = {"material_id": r["Material_No"], "name": r["Material_Name"], "library": (libs or {}).get(r["Lib_No"], r["Lib_No"]),
         "unit": r.get("Unit") or None, "category": r.get("Category") or None, "group": r.get("Grp") or None}
    if "not to use" in str(r["Material_Name"]).lower() or str(r["Material_Name"]).upper().startswith("(NTU)"):
        d["note"] = "marked Not to Use"
    return {k: v for k, v in d.items() if v not in (None, "")}


def _tax_schemes(ids=TAX_SCHEMES):
    """{id: (name, total GST %)} for the allowed plain schemes, re-read from HighRise."""
    rows = _q(f"""SELECT Tax_Scheme_Id, LTRIM(RTRIM(Tax_Scheme_Name)) Name, ISNULL(Tax1, 0) Tax1, ISNULL(Tax2, 0) Tax2
                    FROM HighrisePurchase.dbo.Tax
                   WHERE GUID = 504 AND Status = 0 AND Scheme_Type = 1 AND ISNULL(ReverseCharge, 0) = 0
                     AND ISNULL(Is_Fixed1, 0) = 0 AND ISNULL(Is_Fixed2, 0) = 0
                     AND ISNULL(OnPer1, 100) = 100 AND ISNULL(OnPer2, 100) = 100
                     AND ISNULL(Tax3, 0) = 0 AND ISNULL(Tax4, 0) = 0 AND ISNULL(Tax5, 0) = 0
                     AND ISNULL(Tax6, 0) = 0 AND ISNULL(Tax7, 0) = 0 AND ISNULL(Tax8, 0) = 0
                     AND Tax_Scheme_Id IN ({','.join(str(int(i)) for i in ids) or '0'})""", db=PUR)
    return {int(r["Tax_Scheme_Id"]): (r["Name"], decimal.Decimal(str(r["Tax1"])) + decimal.Decimal(str(r["Tax2"])))
            for r in rows}


def _options(lib_no, unit="", category="", hsn="", group=""):
    out = {}
    lib = int(lib_no)
    w = _words(unit, 2)
    out["units"] = [{"unit_id": r["Unit_No"], "unit": r["U"]} for r in _q(
        f"""SELECT TOP 40 Unit_No, LTRIM(RTRIM(Unit_Name)) U FROM HighriseEngineering.dbo.Unit_LIB WHERE Lib_no = {lib}
            {''.join(f" AND Unit_Name LIKE '%{x}%'" for x in w)} ORDER BY Unit_Name""")]
    if category:
        out["categories"] = [{"category_id": r["MCat_Id"], "category": r["N"]} for r in _q(
            f"""SELECT TOP {MAX_LIST} MCat_Id, LTRIM(RTRIM(MCat_Name)) N FROM HighriseEngineering.dbo.Material_Categories
                 WHERE MCat_Type = 1 AND GUID = 504 AND MCat_Name NOT LIKE '%Not to Use%'
                   {''.join(f" AND MCat_Name LIKE '%{x}%'" for x in _words(category, 3))} ORDER BY MCat_Name""")]
    if hsn:
        out["hsn"] = [{"hsn_id": r["MCat_Id"], "hsn": r["N"], "code": r.get("HSN_Code") or None} for r in _q(
            f"""SELECT TOP {MAX_LIST} MCat_Id, LTRIM(RTRIM(MCat_Name)) N, LTRIM(RTRIM(HSN_Code)) HSN_Code
                  FROM HighriseEngineering.dbo.Material_Categories
                 WHERE MCat_Type = 3 AND GUID = 504
                   {''.join(f" AND (MCat_Name LIKE '%{x}%' OR HSN_Code LIKE '{x}%')" for x in _words(hsn, 2))}
                 ORDER BY MCat_Name""")]
    if group:
        out["groups"] = [{"group_id": r["Material_No"], "group": r["N"]} for r in _q(
            f"""SELECT TOP {MAX_LIST} Material_No, LTRIM(RTRIM(Material_Name)) N FROM HighriseEngineering.dbo.Material_Lib
                 WHERE Lib_No = {lib} AND Lib_childpresent = 1
                   {''.join(f" AND Material_Name LIKE '%{x}%'" for x in _words(group, 3))} ORDER BY Material_Name""")]
    out["tax_schemes"] = [{"tax_scheme_id": k, "name": v[0], "gst_percent": float(v[1])}
                          for k, v in _tax_schemes().items()]
    return out


def _rate(v):
    try:
        r = decimal.Decimal(str(v).replace(",", "").strip())
    except (decimal.InvalidOperation, ValueError):
        raise tasks.ScopeError(f"Rate “{v}” is not a number.") from None
    if r <= 0 or r >= 100000000:
        raise tasks.ScopeError("The rate (before GST) must be more than 0.")
    return r.quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)


def _check_material(user, p):
    """Validate a material add; returns (facts dict, [similar rows]). Raises ScopeError."""
    libs = _libraries()
    lib = int(p["library_id"])
    if lib not in libs:
        raise tasks.ScopeError("Library must be 64 (Standard Library Alcove) or 65 (Alcove Library).")
    name = p["name"]
    if len(name) < 3:
        raise tasks.ScopeError("Give the material's full name (3-60 characters).")
    unit = _q(f"SELECT Unit_No, LTRIM(RTRIM(Unit_Name)) U FROM HighriseEngineering.dbo.Unit_LIB "
              f"WHERE Unit_No = {int(p['unit_id'])} AND Lib_no = {lib}")
    if not unit:
        raise tasks.ScopeError(f"Unit {p['unit_id']} is not a unit of library {lib}. List with highrise_material_options.")
    cats = {int(r["MCat_Id"]): r for r in _q(
        f"""SELECT MCat_Id, MCat_Type, LTRIM(RTRIM(MCat_Name)) N FROM HighriseEngineering.dbo.Material_Categories
             WHERE GUID = 504 AND MCat_Id IN ({int(p['category_id'])}, {int(p.get('hsn_id') or 0)})""")}
    cat = cats.get(int(p["category_id"]))
    if not cat or int(cat["MCat_Type"]) != 1 or "not to use" in cat["N"].lower():
        raise tasks.ScopeError(f"Category {p['category_id']} is not a material category. List with highrise_material_options.")
    if not _has_category(user, cat["MCat_Id"]):
        raise tasks.ScopeError(f"HighRise user {user} has no right to material category {cat['N']}.")
    hsn = None
    if int(p.get("hsn_id") or 0):
        hsn = cats.get(int(p["hsn_id"]))
        if not hsn or int(hsn["MCat_Type"]) != 3:
            raise tasks.ScopeError(f"{p['hsn_id']} is not an HSN entry. List with highrise_material_options (hsn).")
    group = None
    if int(p.get("group_id") or 0):
        g = _q(f"SELECT Material_No, LTRIM(RTRIM(Material_Name)) N FROM HighriseEngineering.dbo.Material_Lib "
               f"WHERE Material_No = {int(p['group_id'])} AND Lib_No = {lib} AND Lib_childpresent = 1")
        if not g:
            raise tasks.ScopeError(f"{p['group_id']} is not a group of library {lib}.")
        group = g[0]
    schemes = _tax_schemes([int(p["tax_scheme_id"])])
    if int(p["tax_scheme_id"]) not in schemes:
        raise tasks.ScopeError("That tax scheme is not offered here (only plain CGST + SGST input schemes); "
                               "see tax_schemes in highrise_material_options, or add it on the website.")
    sname, pct = schemes[int(p["tax_scheme_id"])]
    basic = decimal.Decimal(p["basic_rate"])
    tax = (basic * pct / 100).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)
    similar = _similar_materials(name)
    same = [r for r in similar if _norm(r["Material_Name"]) == _norm(name)]
    if any(int(r["Lib_No"]) == lib for r in same):
        r = next(r for r in same if int(r["Lib_No"]) == lib)
        raise tasks.ScopeError(f"“{r['Material_Name']}” already exists in {libs[lib]} (material id {r['Material_No']}): "
                               "use it, or give a clearly different name.")
    facts = {"library": libs[lib], "unit": unit[0]["U"], "category": cat["N"], "hsn": hsn["N"] if hsn else None,
             "group": group["N"] if group else None, "scheme": sname, "pct": pct, "basic": basic, "tax": tax,
             "same_other_library": same}
    return facts, [r for r in similar if r not in same and "not to use" not in r["Material_Name"].lower()][:8]


def _material_args(args):
    p = {"library_id": _int(args.get("library_id"), "library (64 or 65)"),
         "name": _clean(args.get("name"), 60),
         "unit_id": _int(args.get("unit_id"), "unit"),
         "category_id": _int(args.get("category_id"), "category"),
         "hsn_id": int(args.get("hsn_id") or 0) if str(args.get("hsn_id") or "0").isdigit() else 0,
         "group_id": int(args.get("group_id") or 0) if str(args.get("group_id") or "0").isdigit() else 0,
         "tax_scheme_id": _int(args.get("tax_scheme_id"), "tax scheme"),
         "basic_rate": str(_rate(args.get("basic_rate"))),
         "specification": _clean(args.get("specification"), 500)}
    if len(_clean(args.get("name"), 200)) > 60:
        raise tasks.ScopeError("HighRise keeps material names to 60 characters: shorten it (put details in specification).")
    return p


# ── supplier reads ──────────────────────────────────────────────────────────
def _suppliers_like(name, limit=MAX_LIST):
    words = _words(name, 5)
    if not words:
        return []
    return _q(f"""SELECT TOP {int(limit)} * FROM (
                    SELECT S.SuppNo, LTRIM(RTRIM(S.SuppNm)) SuppNm, S.Vendor_Status, {_score('S.SuppNm', words)} Score,
                           (SELECT TOP 1 LTRIM(RTRIM(St.State)) FROM HighrisePurchase.dbo.Statewise_RegNos R
                              JOIN Accounts.dbo.State St ON St.State_ID = R.State_Id
                             WHERE R.Ref_Type = 1 AND R.Ref_Id = S.SuppNo AND ISNULL(R.Reg_No, '') <> '') GstState
                      FROM HighrisePurchase.dbo.Supplier S WHERE S.GUID = 504 AND ISNULL(S.Status, 0) = 0) X
                   WHERE X.Score >= {_need(words)} ORDER BY X.Score DESC, X.SuppNm""", db=PUR, limit=limit)


def _supplier_by_gstin(g):
    """Suppliers holding this GSTIN (g validated by W.gstin_ok, so safe in the text)."""
    return _q(f"""SELECT DISTINCT S.SuppNo, LTRIM(RTRIM(S.SuppNm)) SuppNm, S.Vendor_Status, NULL GstState
                    FROM HighrisePurchase.dbo.Statewise_RegNos R JOIN HighrisePurchase.dbo.Supplier S ON S.SuppNo = R.Ref_Id
                   WHERE R.Ref_Type = 1 AND LTRIM(RTRIM(R.Reg_No)) = '{g}' AND S.GUID = 504""", db=PUR)


def _supplier_by_pan(pan):
    """Suppliers with this PAN (from a validated GSTIN). Only number, name and status are read."""
    return _q(f"""SELECT SuppNo, LTRIM(RTRIM(SuppNm)) SuppNm, Vendor_Status, NULL GstState FROM HighrisePurchase.dbo.Supplier
                   WHERE GUID = 504 AND ISNULL(Status, 0) = 0 AND LTRIM(RTRIM(itno)) = '{pan}'""", db=PUR)


def _show_supplier(r):
    d = {"supplier_id": r["SuppNo"], "name": r["SuppNm"],
         "status": SUPPLIER_STATUS.get(int(r.get("Vendor_Status") or 0), str(r.get("Vendor_Status"))),
         "gst_registered_in": r.get("GstState") or None}
    return {k: v for k, v in d.items() if v not in (None, "")}


def _state_for(g):
    st = _q(f"SELECT State_ID, LTRIM(RTRIM(State)) State FROM Accounts.dbo.State WHERE State_Code = '{g[:2]}'", db=PUR)
    if not st:
        raise tasks.ScopeError(f"No HighRise state for GST state code {g[:2]}.")
    return st[0]


def _supplier_args(args):
    g = re.sub(r"\s", "", str(args.get("gstin") or "")).upper()
    if g and not W.gstin_ok(g):
        raise tasks.ScopeError(f"“{g}” is not a valid GSTIN (15 characters, check digit wrong?).")
    mobile = re.sub(r"[^0-9]", "", str(args.get("mobile") or ""))
    if mobile.startswith("91") and len(mobile) == 12:
        mobile = mobile[2:]
    if mobile and not re.match(r"^[6-9][0-9]{9}$", mobile):
        raise tasks.ScopeError("Mobile must be a 10-digit Indian mobile number.")
    email = _clean(args.get("email"), 100)
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$", email):
        raise tasks.ScopeError(f"“{email}” is not an email address.")
    cats = []
    for c in args.get("category_ids") or []:
        try:
            cats.append(int(c))
        except (TypeError, ValueError):
            raise tasks.ScopeError("category_ids must be category ids from highrise_material_options.") from None
    if len(set(cats)) > W.MAX_CATEGORIES:
        raise tasks.ScopeError(f"At most {W.MAX_CATEGORIES} categories here; add more on the website.")
    p = {"name": _clean(args.get("name"), 60), "address": _clean(args.get("address"), 150), "gstin": g,
         "contact": _clean(args.get("contact_person"), 50), "mobile": mobile,
         "phone": re.sub(r"[^0-9+ -]", "", str(args.get("phone") or ""))[:30], "email": email,
         "categories": sorted(set(cats))}
    if len(p["name"]) < 3:
        raise tasks.ScopeError("Give the supplier's registered name (3-60 characters).")
    if len(_clean(args.get("name"), 200)) > 60:
        raise tasks.ScopeError("HighRise keeps supplier names to 60 characters: shorten it.")
    if len(p["address"]) < 5:
        raise tasks.ScopeError("Give the supplier's office address.")
    return p


def _check_supplier(p):
    """Duplicate checks; returns (state row or None, category names, [warnings], [similar rows]). Raises ScopeError."""
    similar = _suppliers_like(p["name"])
    same = [r for r in similar if _norm(r["SuppNm"]) == _norm(p["name"])]
    if same:
        r = same[0]
        raise tasks.ScopeError(f"Supplier “{r['SuppNm']}” already exists (id {r['SuppNo']}, "
                               f"{SUPPLIER_STATUS.get(int(r['Vendor_Status'] or 0), '')}): not adding it again.")
    state, warns = None, []
    if p["gstin"]:
        g = p["gstin"]
        dup = _supplier_by_gstin(g)
        if dup:
            raise tasks.ScopeError(f"GSTIN {g} is already on supplier “{dup[0]['SuppNm']}” (id {dup[0]['SuppNo']}).")
        for r in _supplier_by_pan(g[2:12]):
            st = int(r["Vendor_Status"] or 0)
            if st in BLOCKED_STATUS:
                raise tasks.ScopeError(f"The PAN in this GSTIN belongs to supplier “{r['SuppNm']}”, which is "
                                       f"{SUPPLIER_STATUS[st]} in HighRise: not adding. Ask the purchase team.")
            warns.append(f"same PAN as existing supplier “{r['SuppNm']}” (id {r['SuppNo']}, {SUPPLIER_STATUS.get(st, st)}) "
                         "-- another branch / state of the same firm?")
        state = _state_for(g)
    names = []
    if p["categories"]:
        rows = {int(r["MCat_Id"]): r["N"] for r in _q(
            f"""SELECT MCat_Id, LTRIM(RTRIM(MCat_Name)) N FROM HighriseEngineering.dbo.Material_Categories
                 WHERE MCat_Type = 1 AND GUID = 504 AND MCat_Id IN ({','.join(str(c) for c in p['categories'])})""")}
        missing = [c for c in p["categories"] if c not in rows]
        if missing:
            raise tasks.ScopeError(f"Not material categories: {', '.join(map(str, missing))}.")
        names = [rows[c] for c in p["categories"]]
    return state, names, warns, similar[:8]


# ── tools ───────────────────────────────────────────────────────────────────
TOOLS = [
    {"name": "highrise_material_search",
     "description": "Search HighRise's material library (Alcove libraries 64 / 65) by name words: material id, "
                    "name, library, unit, category, group. Use before adding a material, to avoid duplicates.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Words of the material name."},
         "library_id": {"type": "integer", "description": "64 Standard Library Alcove or 65 Alcove Library."}},
         "required": ["name"]},
     "who": hw.identities},
    {"name": "highrise_material_options",
     "description": "Ids needed to add a HighRise material: units of the library, material categories, HSN "
                    "entries and groups matching the words, and the allowed tax schemes with GST %.",
     "input_schema": {"type": "object", "properties": {
         "library_id": {"type": "integer"}, "unit": {"type": "string"}, "category": {"type": "string"},
         "hsn": {"type": "string", "description": "HSN code or words."}, "group": {"type": "string"}},
         "required": ["library_id"]},
     "who": hw.identities},
    {"name": "highrise_prepare_material",
     "description": "Prepare adding ONE new material to the HighRise material library (ids from "
                    "highrise_material_options). Shows the summary with look-alike materials; saved only after YES.",
     "input_schema": {"type": "object", "properties": {
         "library_id": {"type": "integer"}, "name": {"type": "string", "description": "Up to 60 characters."},
         "unit_id": {"type": "integer"}, "category_id": {"type": "integer"}, "hsn_id": {"type": "integer"},
         "group_id": {"type": "integer"}, "basic_rate": {"type": "number", "description": "Rate before GST."},
         "tax_scheme_id": {"type": "integer"}, "specification": {"type": "string"}},
         "required": ["library_id", "name", "unit_id", "category_id", "basic_rate", "tax_scheme_id"]},
     "who": hw.identities},
    {"name": "highrise_supplier_search",
     "description": "Search HighRise suppliers by name words or GSTIN: supplier id, name, status, GST state. "
                    "No contacts, PAN or bank details.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "gstin": {"type": "string"}}},
     "who": hw.identities},
    {"name": "highrise_prepare_supplier",
     "description": "Prepare adding ONE new supplier to HighRise (saved as Unapproved; the purchase team approves "
                    "it and completes MSME / bank details on the website). Never include bank details. YES first.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "address": {"type": "string"},
         "gstin": {"type": "string", "description": "15-character GSTIN, if GST registered."},
         "contact_person": {"type": "string"}, "mobile": {"type": "string"}, "phone": {"type": "string"},
         "email": {"type": "string"},
         "category_ids": {"type": "array", "items": {"type": "integer"},
                          "description": "Material category ids (highrise_material_options) the supplier supplies."}},
         "required": ["name", "address"]},
     "who": _supplier_add_allowed},
]


def run(scope, phone, name, args, state):
    hw._require_configured()
    me = hi._actor(scope)
    if name == "highrise_material_search":
        lib = int(args.get("library_id") or 0)
        if lib and lib not in W.LIBRARIES:
            raise tasks.ScopeError("Library must be 64 or 65.")
        if not _words(args.get("name")):
            raise tasks.ScopeError("Give a word or two of the material's name.")
        libs = _libraries()
        rows = _similar_materials(args.get("name"), lib)
        return {"count": len(rows), "materials": [_show_material(r, libs) for r in rows],
                "note": "Nothing here? It can be added with highrise_prepare_material." if not rows else
                        f"Up to {MAX_LIST} shown."}
    if name == "highrise_material_options":
        lib = _int(args.get("library_id"), "library (64 or 65)")
        if lib not in W.LIBRARIES:
            raise tasks.ScopeError("Library must be 64 (Standard Library Alcove) or 65 (Alcove Library).")
        return {"library_id": lib, **_options(lib, args.get("unit"), args.get("category"), args.get("hsn"),
                                              args.get("group"))}
    if name == "highrise_prepare_material":
        me = _maker(scope, MATERIAL_PAGE, "Material Library")
        p = _material_args(args)
        f, similar = _check_material(me["user"], p)
        lines = [f"HighRise: ADD MATERIAL to {f['library']}, as {_who(me)}",
                 f"• Name: {p['name']}", f"• Unit: {f['unit']}", f"• Category: {f['category']}",
                 f"• HSN: {f['hsn'] or '— none (GST documents need it: better pick one)'}"]
        if f["group"]:
            lines.append(f"• Under group: {f['group']}")
        lines.append(f"• Rate: {f['basic']} + GST {f['tax']} ({f['scheme']}) = {f['basic'] + f['tax']}")
        if p["specification"]:
            lines.append(f"• Specification: {p['specification']}")
        for r in f["same_other_library"]:
            lines.append(f"⚠ The same name is already in the other library (material id {r['Material_No']}).")
        if similar:
            lines.append("Look-alikes already in HighRise (use one of these instead if it is the same thing):")
            lines += [f"  – {r['Material_Name']} (id {r['Material_No']}, {r.get('Unit') or ''})" for r in similar]
        lines.append("Reply YES to add it in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {**p, "uid": me["uid"], "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "add_material", params, "\n".join(lines), m)
    if name == "highrise_supplier_search":
        g = re.sub(r"\s", "", str(args.get("gstin") or "")).upper()
        if g:
            if not W.gstin_ok(g):
                raise tasks.ScopeError(f"“{g}” is not a valid GSTIN.")
            rows = _supplier_by_gstin(g)
        elif _words(args.get("name")):
            rows = _suppliers_like(args.get("name"))
        else:
            raise tasks.ScopeError("Give the supplier's name words or GSTIN.")
        return {"count": len(rows), "suppliers": [_show_supplier(r) for r in rows],
                "note": "Contacts, PAN and bank details are not shown on WhatsApp."}
    if name == "highrise_prepare_supplier":
        me = _maker(scope, SUPPLIER_PAGE, "Supplier Master")
        p = _supplier_args(args)
        st, cats, warns, similar = _check_supplier(p)
        lines = [f"HighRise: ADD SUPPLIER (status Unapproved), as {_who(me)}", f"• Name: {p['name']}",
                 f"• Address: {p['address']}",
                 f"• GSTIN: {p['gstin']} ({st['State']})" if p["gstin"] else "• GSTIN: none (unregistered supplier)"]
        for k, label in (("contact", "Contact person"), ("mobile", "Mobile"), ("phone", "Phone"), ("email", "Email")):
            if p[k]:
                lines.append(f"• {label}: {p[k]}")
        if cats:
            lines.append(f"• Supplies: {', '.join(cats)}")
        lines += [f"⚠ {w}" for w in warns]
        if similar:
            lines.append("Similar suppliers already in HighRise (is it one of these?):")
            lines += [f"  – {r['SuppNm']} (id {r['SuppNo']}, {SUPPLIER_STATUS.get(int(r['Vendor_Status'] or 0), '')})"
                      for r in similar]
        lines.append("The purchase team then completes MSME / bank details and approves it on the HighRise website "
                     "(bank details are never taken on WhatsApp).")
        lines.append("Reply YES to add it in HighRise (live), NO to cancel.")
        m = scope.me or {}
        params = {**p, "uid": me["uid"], "by": m.get("name") or "", "code": m.get("emp_code") or ""}
        return features.propose(phone, NAME, "add_supplier", params, "\n".join(lines), m)
    raise tasks.ScopeError("Unknown HighRise master request.")


# ── the confirmed writes ────────────────────────────────────────────────────
def _add_material(params, actor, phone):
    hw._require_configured()
    me = _me(params, actor)
    if not me:
        return "HighRise: material not added: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"], MATERIAL_PAGE):
        return f"HighRise: material not added: {me['user']} no longer has the Material Library right."
    try:
        f, _ = _check_material(me["user"], params)
    except tasks.ScopeError as exc:
        return f"HighRise: material not added: {exc}"
    try:
        no, _tree = W.add_material(int(params["library_id"]), params["name"], int(params["unit_id"]),
                                   int(params["category_id"]), int(params.get("hsn_id") or 0),
                                   int(params.get("group_id") or 0), f["basic"], int(params["tax_scheme_id"]),
                                   f["tax"], params.get("specification") or "", me["user"], host=_host(params))
    except highrise_direct.HighRiseError as exc:
        return f"HighRise: material not added: {exc}"
    return (f"✓ HighRise: material {no} “{params['name']}” added to {f['library']} ({f['unit']}, {f['category']}). "
            "It can now be estimated on tasks and indented.")


def _add_supplier(params, actor, phone):
    if not SUPPLIER_ADD:
        return "HighRise: supplier not added: adding suppliers from WhatsApp is switched off."
    hw._require_configured()
    me = _me(params, actor)
    if not me:
        return "HighRise: supplier not added: you are no longer linked to that HighRise user."
    if not hi.has_page(me["user"], SUPPLIER_PAGE):
        return f"HighRise: supplier not added: {me['user']} no longer has the Supplier Master right."
    try:
        st, _cats, _w, _s = _check_supplier(params)
    except tasks.ScopeError as exc:
        return f"HighRise: supplier not added: {exc}"
    try:
        no = W.add_supplier(params["name"], params["address"], me["user"], state_id=int(st["State_ID"]) if st else 0,
                            gstin=params.get("gstin") or "", contact=params.get("contact") or "",
                            mobile=params.get("mobile") or "", phone=params.get("phone") or "",
                            email=params.get("email") or "", categories=params.get("categories") or [],
                            remark=_tag(params, me), host=_host(params))
    except highrise_direct.HighRiseError as exc:
        return f"HighRise: supplier not added: {exc}"
    return (f"✓ HighRise: supplier {no} “{params['name']}” added as Unapproved. The purchase team completes MSME / "
            "bank details and approves it on the website before POs.")


ACTIONS = {"add_material": _add_material, "add_supplier": _add_supplier}
