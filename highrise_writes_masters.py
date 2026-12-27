"""
HighRise masters from WhatsApp (owner, 27-Dec-2026 "do"): ADDING a material to
the Material Library and ADDING a supplier, with HighRise's own save procedures.
Same pattern as highrise_direct's writes: one fixed statement, typed %d / %s
parameters, autocommit, outputs through a final SELECT, called only from a
YES-confirmed features/highrise_masters action. Nothing here edits or deletes.

add_material()  HighriseEngineering.dbo.SP_MATERIALLIB_INSERT -- what the web
                Material Library page (Engineering menu 53,
                MasterLibrary/MaterialLibrary.aspx) runs: numbers the material
                (max + 1), builds its Tree_id under the chosen group, writes the
                audit trail (process 102, Trail_Type 1). The procedure has NO
                duplicate-name check: features/highrise_masters checks first.
add_supplier()  HighrisePurchase.dbo.SP_Supplier_InsertUpdate with @suppno 0
                (insert branch: numbers the supplier, audit trail 201), then --
                as the web Supplier Master page (Purchase menu 68) does for a GST
                registered supplier -- Sp_Statewise_RegNos_InsertUpdate (state
                GSTIN row: Registered 1, Composit 0, Status 0) and
                SP_SupplierCategory_Insert per material category (status 0). All
                in one transaction (XACT_ABORT), so a half-made supplier is never
                left behind. Vendor_Status is always 0 "Unapproved": the purchase
                team completes MSME / legal / bank details and approves on the
                website. Bank details are never written (they live in Accounts
                ledgers, not in these procedures); PAN is only the one inside the
                GSTIN (characters 3-12), as every GST-registered supplier added on
                the web in the last 180 days has it, and is never shown back.
"""

import decimal
import re

import highrise_direct
from highrise_direct import HighRiseError

ENG, PUR = "HighriseEngineering", "HighrisePurchase"
LIBRARIES = (64, 65)                 # Alcove (GUID 504) material libraries: Standard Library Alcove, Alcove Library
GUID = 504
MAX_CATEGORIES = 5

_ADD_MATERIAL = ("SET NOCOUNT ON; DECLARE @no int = 0, @tree nvarchar(60) = N''; "
                 "EXEC dbo.SP_MATERIALLIB_INSERT @Lib_No = %d, @Material_Name = %s, @Type_No = %d, "
                 "@Lib_childpresent = 0, @Unit_Technical = %d, @Price = %s, @Transport_Charges = 0, "
                 "@Small_Ord_qty = 0, @Pay_Period = 0, @MCat1_Id = %d, @MCat2_Id = 0, @Master_no = 0, "
                 "@Material_No = @no OUTPUT, @mode = 0, @Mcat3_id = %d, @TreeId = @tree OUTPUT, @UserName = %s, "
                 "@Price_Basic = %s, @Tax_Scheme_Id = %d, @Tax_Amt = %s, @Specification = %s, @HostName = %s, "
                 "@ShowMatNoTreeIdAsOutPut = 0; "
                 "SELECT @no AS Material_No, @tree AS TreeId;")

_CAT = ("IF %d > 0 EXEC dbo.SP_SupplierCategory_Insert @Suppno = @id, @Category_Code = %d, @Status = 0, "
        "@UserName = %s, @GUID = 504; ")

_ADD_SUPPLIER = ("SET NOCOUNT ON; SET XACT_ABORT ON; DECLARE @id int = 0, @d datetime = GETDATE(); "
                 "IF EXISTS (SELECT 1 FROM dbo.Supplier WHERE SuppNo = 0) "
                 "THROW 50001, 'Supplier 0 exists: not adding (the procedure would overwrite it).', 1; "
                 "BEGIN TRAN; "
                 "EXEC dbo.SP_Supplier_InsertUpdate @suppno = @id OUTPUT, @suppnm = %s, @phoneoff = %s, @faxno = '', "
                 "@addressoff = %s, @addressresi = '', @phoneresi = '', @mobile = %s, @pager = '', @cstno = '', "
                 "@lstno = '', @addressgodown = '', @weeklyoff = 0, @creditcapacity = 0, @grading = '', @itno = %s, "
                 "@regidate = @d, @ownernm = %s, @email = %s, @Group_Id = 0, @User_Name = %s, @Status = 0, "
                 "@Vender_Status = 0, @NoOFEmp = 0, @Machinery_Used = '', @Remark = %s, @Vender_Type = 1, "
                 "@Org_Type = 0, @Annual_TurnOver = '', @GUID = 504, @Host_Name = %s; "
                 "IF ISNULL(@id, 0) = 0 THROW 50002, 'HighRise did not number the supplier.', 1; "
                 "IF %s <> '' EXEC dbo.Sp_Statewise_RegNos_InsertUpdate @Ref_Id = @id, @Ref_Type = 1, @State_Id = %d, "
                 "@Registered = 1, @Composit = 0, @Reg_No = %s, @Reg_date = NULL, @Remark = '', @Status = 0, "
                 "@Entry_Date = @d, @User_Name = %s, @Address = %s; "
                 + _CAT * MAX_CATEGORIES +
                 "COMMIT; SELECT @id AS SuppNo;")

_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_ok(g):
    """GSTIN format and check digit (the GSTN mod-36 checksum)."""
    g = str(g or "").strip().upper()
    if not _GSTIN_RE.match(g):
        return False
    total = 0
    for i, ch in enumerate(g[:14]):
        p = _B36.index(ch) * (2 if i % 2 else 1)
        total += p // 36 + p % 36
    return _B36[(36 - total % 36) % 36] == g[14]


def _text(s, n):
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def _user(user_name, n=50):
    u = str(user_name or "").strip()[:n]
    if not u:
        raise HighRiseError("No HighRise user to act as.")
    return u


def _money(v):
    m = decimal.Decimal(str(v)).quantize(decimal.Decimal("0.01"), rounding=decimal.ROUND_HALF_UP)
    if m < 0 or m >= decimal.Decimal("1000000000"):
        raise HighRiseError("Amount out of range.")
    return m


def material_params(lib_no, name, unit_no, mcat1, hsn_mcat3, group_no, basic, tax_scheme_id, tax_amt,
                    specification, user_name, host="WhatsApp"):
    if int(lib_no) not in LIBRARIES:
        raise HighRiseError("Only Alcove's material libraries.")
    name = _text(name, 60)
    if len(name) < 3:
        raise HighRiseError("Material name too short.")
    if int(unit_no) <= 0 or int(mcat1) <= 0:
        raise HighRiseError("Unit and category are needed.")
    basic, tax = _money(basic), _money(tax_amt)
    if basic <= 0:
        raise HighRiseError("The rate must be more than 0.")
    return (int(lib_no), name, int(group_no or 0), int(unit_no), basic + tax, int(mcat1), int(hsn_mcat3 or 0),
            _user(user_name), basic, int(tax_scheme_id), tax, _text(specification, 4000), _text(host, 50))


def add_material(*args, **kw):
    """Add one material; returns (Material_No, Tree_id)."""
    out = highrise_direct._run_out(ENG, _ADD_MATERIAL, material_params(*args, **kw), "Material_No")
    if not out or not int(out.get("Material_No") or 0):
        raise HighRiseError("HighRise did not add the material (no number returned).")
    return int(out["Material_No"]), str(out.get("TreeId") or "").strip()


def supplier_params(name, address, user_name, state_id=0, gstin="", contact="", mobile="", phone="", email="",
                    categories=(), remark="", host="WhatsApp"):
    name = _text(name, 60)
    if len(name) < 3:
        raise HighRiseError("Supplier name too short.")
    address = _text(address, 150)
    if len(address) < 5:
        raise HighRiseError("The supplier's address is needed.")
    g = str(gstin or "").strip().upper()
    if g and not gstin_ok(g):
        raise HighRiseError("Not a valid GSTIN.")
    if g and int(state_id or 0) <= 0:
        raise HighRiseError("No state for the GSTIN.")
    cats = [int(c) for c in categories or [] if int(c) > 0]
    if len(cats) > MAX_CATEGORIES:
        raise HighRiseError(f"At most {MAX_CATEGORIES} categories.")
    cats += [0] * (MAX_CATEGORIES - len(cats))
    user = _user(user_name)
    params = [name, _text(phone, 50), address, _text(mobile, 50), g[2:12] if g else "", _text(contact, 50),
              _text(email, 100), user, _text(remark, 255), _text(host, 50),
              g, int(state_id or 0), g, user, address]
    for c in cats:
        params += [c, c, user[:30]]
    return tuple(params)


def add_supplier(*args, **kw):
    """Add one supplier (Unapproved), its state GSTIN row and categories; returns SuppNo."""
    out = highrise_direct._run_out(PUR, _ADD_SUPPLIER, supplier_params(*args, **kw), "SuppNo")
    if not out or not int(out.get("SuppNo") or 0):
        raise HighRiseError("HighRise did not add the supplier (no number returned).")
    return int(out["SuppNo"])
