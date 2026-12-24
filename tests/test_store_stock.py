import unittest
from unittest import mock

import features
import highrise_direct
import mcp_client
import tasks
from features import _highrise_stock as hr
from features import purchase
from features import store_stock as ss
from tests.fake import FakeDB, new_state, patch_all, scope

# A sample map in the documented shape (the real one is filled after discovery).
SAMPLE_MAP = {
    "db": "HighrisePurchase",
    "items": {"table": "dbo.ItemMaster", "id": "ItemId", "name": "ItemName", "code": "ItemCode", "unit": "UOM"},
    "stock": {"table": "dbo.StoreStock", "item": "ItemId", "store": "StoreName", "project": "ProjectName",
              "qty": "ClosingQty"},
    "receipts": {"table": "dbo.GRNDetail", "item": "ItemId", "store": "StoreName", "date": "GRNDate"},
    "issues": {"table": "dbo.IssueDetail", "item": "ItemId", "store": "StoreName", "date": "IssueDate"},
    "orders": {"table": "dbo.PODetail", "item": "ItemId", "store": "StoreName", "no": "PONo", "qty": "POQty",
               "received": "RecdQty", "due": "DeliveryDate", "rate": "Rate", "where": "[POStatus] = N'Open'"},
    "indents": {"table": "dbo.IndentDetail", "item": "ItemId", "store": "StoreName", "no": "IndentNo",
                "qty": "IndentQty", "required_by": "RequiredDate"},
    "reorder": {"table": "dbo.ReorderLevel", "item": "ItemId", "store": "StoreName", "level": "ReorderQty"},
}

HR_ROWS = {
    "[dbo].[ItemMaster]": [{"id": 101, "name": "CEMENT OPC 53 GRADE", "code": "CEM001", "unit": "BAG"},
                           {"id": 102, "name": "CEMENT PPC", "code": "CEM002", "unit": "BAG"}],
    "[dbo].[StoreStock]": [{"item": 101, "store": "SANGAM STORE", "qty": 250.0},
                           {"item": 102, "store": "SANGAM STORE", "qty": 40.0}],
    "[dbo].[GRNDetail]": [{"item": 101, "store": "SANGAM STORE", "d": "2026-12-08T11:00:00"}],
    "[dbo].[IssueDetail]": [{"item": 101, "store": "SANGAM STORE", "d": "2026-12-10T09:30:00"}],
    "[dbo].[PODetail]": [{"item": 101, "store": "SANGAM STORE", "no": "PO/26/77", "qty": 500, "received": 100,
                          "due": "2026-12-16", "rate": 365.5}],
    "[dbo].[IndentDetail]": [{"item": 101, "store": "SANGAM STORE", "no": "IND-990", "qty": 300,
                              "required_by": "2026-12-20"}],
    "[dbo].[ReorderLevel]": [{"item": 101, "store": "SANGAM STORE", "lvl": 400},
                             {"item": 102, "store": "SANGAM STORE", "lvl": 30}],
}


class FakeHighRise:
    def __init__(self, rows=None, down=False):
        self.rows, self.down, self.sql = rows if rows is not None else HR_ROWS, down, []

    def __call__(self, name, args):
        assert name == "highrise_query", name
        if self.down:
            raise mcp_client.MCPError("Error executing tool highrise_query: The HighRise SQL Server (10.10.0.12) "
                                      "is not reachable.")
        self.sql.append(args["sql"])
        assert args["database"] == "HighrisePurchase"
        assert "LIMIT" not in args["sql"]
        for table, rows in self.rows.items():
            if f"FROM {table}" in args["sql"]:
                return {"columns": list(rows[0]) if rows else [], "rows": [list(r.values()) for r in rows]}
        return {"columns": [], "rows": []}


PROJECTS = [{"id": 1, "code": "SANGAM", "name": "New Kolkata Sangam"}]


def _erp_db(ledger=None):
    return FakeDB({
        "construction_erp.user_roles": [],
        "FROM construction_erp.projects": PROJECTS,
        "FROM construction_erp.items": [{"id": 7, "code": "CEM-OPC53", "name": "Cement OPC 53 grade",
                                         "category": "Cement", "uom": "BAG"}],
        "FROM construction_erp.stock_buffers": [{"project_id": 1, "item_id": 7, "target_qty": 900,
                                                 "code": "CEM-OPC53", "name": "Cement OPC 53 grade", "uom": "BAG"}],
        "FROM construction_erp.stock_ledger": ledger if ledger is not None else [],
        "FROM construction_erp.po_lines": [],
        "FROM construction_erp.requisitions": [],
        "FROM construction_erp.transfers": [],
        "material_stock_opening": [{"materials_name": "Cuplock Vertical 3m"}],
    })


def _deny_erp():
    def deny(sql):
        raise RuntimeError("You do not have access to the database 'construction_erp'.")
    return FakeDB({"construction_erp": deny, "material_stock_opening": []})


def _nobody():
    s = scope("AR009999")
    s.me.update(department="Human Resource", designation="Executive")
    return s


PIPE = {"visible": "all purchase tasks", "tasks": [
    {"task_id": 4001, "material": "Cement OPC 53", "project": "NEW KOLKATA - SANGAM", "qty": 2000, "unit": "BAG",
     "stage": "PO to Delivery", "po_no": "PO-9", "po_delivery_date": "18 Dec 2026", "with": "Someone"}],
    "not_listed": 0}


class Base(unittest.TestCase):
    def setUp(self):
        self.hr = FakeHighRise()
        p1 = mock.patch.object(hr, "HR_MAP", SAMPLE_MAP)
        p2 = mock.patch.object(mcp_client, "call_tool", self.hr)
        p3 = mock.patch.object(purchase, "purchase_list", return_value=PIPE)
        p4 = mock.patch.object(highrise_direct, "configured", return_value=False)   # MCP path, as faked
        for p in (p1, p2, p3, p4):
            p.start()
            self.addCleanup(p.stop)


class HighRiseStockTests(Base):
    def test_registered_for_everyone(self):
        self.assertIn("store_stock", [m.NAME for m in features.modules()])
        with patch_all(_deny_erp()):
            names = [t["name"] for t in features.tools_for(_nobody())]
        self.assertIn("stock_check", names)
        self.assertIn("stock_low", names)

    def test_cement_at_sangam_from_highrise(self):
        with patch_all(_deny_erp()):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "cement opc", "project": "Sangam"}, new_state())
        first = out["highrise"]["items"][0]
        self.assertEqual((first["code"], first["unit"]), ("CEM001", "BAG"))       # best fuzzy match first
        store = first["stores"][0]
        self.assertEqual((store["store"], store["on_hand"]), ("SANGAM STORE", 250))
        self.assertEqual(store["last_receipt"], "08 Dec 2026")
        self.assertEqual(store["last_issue"], "10 Dec 2026")
        self.assertTrue(store["below_reorder"])
        po = first["open_pos"][0]
        self.assertEqual((po["po_no"], po["pending_qty"], po["due"]), ("PO/26/77", 400, "16 Dec 2026"))
        self.assertNotIn("rate", po)                                              # not full access
        self.assertEqual(first["open_indents"][0]["indent_no"], "IND-990")
        self.assertEqual(out["purchase_fms"]["open_tasks"][0]["po_no"], "PO-9")
        self.assertNotIn("construction_erp", out)                                 # unreadable: omitted
        self.assertTrue(any("LIKE N'%Sangam%'" in q for q in self.hr.sql))

    def test_rates_only_for_full_access(self):
        with patch_all(_deny_erp()):
            out = ss.run(scope("AR002251", all_access=True), "1", "stock_check", {"material": "cement opc"},
                         new_state())
        self.assertEqual(out["highrise"]["items"][0]["open_pos"][0]["rate"], 365.5)

    def test_scrub_contact_and_bank_only_for_full_access(self):
        # owner, 24-Dec-2026: full access sees all data, personal and bank included
        row = {"po_no": "1", "VendorMobile": "9", "BankAccountNo": "x", "Rate": 5, "qty": 1}
        self.assertEqual(hr.scrub(row, False), {"po_no": "1", "qty": 1})
        self.assertEqual(hr.scrub(row, True), row)

    def test_user_text_is_a_literal_only(self):
        with patch_all(_deny_erp()):
            ss.run(_nobody(), "1", "stock_check", {"material": "cement'; DROP TABLE x --", "project": "a' OR 1=1"},
                   new_state())
        joined = " ".join(self.hr.sql)
        self.assertNotIn("';", joined)
        self.assertNotIn("1=1", joined)
        self.assertNotIn("--", joined)
        with self.assertRaises(ValueError):
            hr.ident("dbo.Item]; DROP")

    def test_no_match(self):
        self.hr.rows = {}
        with patch_all(_deny_erp()):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "unobtainium"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                ss.run(_nobody(), "1", "stock_check", {"material": "'"}, new_state())
        self.assertIn("no_match", out["highrise"])

    def test_stock_low_from_highrise(self):
        with patch_all(_deny_erp()):
            out = ss.run(_nobody(), "1", "stock_low", {"project": "Sangam"}, new_state())
        self.assertEqual(out["source"], "HighRise")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["low"][0]["material"], "CEMENT OPC 53 GRADE")
        self.assertEqual((out["low"][0]["on_hand"], out["low"][0]["reorder_level"]), (250, 400))

    def test_highrise_down(self):
        self.hr.down = True
        with patch_all(_deny_erp()):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "cement", "project": "Sangam"}, new_state())
            low = ss.run(_nobody(), "1", "stock_low", {"project": "Sangam"}, new_state())
        self.assertFalse(out["highrise"]["available"])
        self.assertIn("down", out["highrise"]["note"])
        self.assertEqual(out["purchase_fms"]["open_tasks"][0]["task_id"], 4001)   # the add-on still answers
        self.assertIn("No reorder levels", low["note"])
        self.assertFalse(low["highrise"]["available"])

    def test_not_mapped_says_so_without_querying(self):
        with mock.patch.object(hr, "HR_MAP", None), patch_all(_deny_erp()):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "cement"}, new_state())
        self.assertIn("not mapped", out["highrise"]["note"])
        self.assertEqual(self.hr.sql, [])

    def test_scaffolding_material_adds_central_stock(self):
        from features import scaffolding
        self.hr.rows = {}
        with patch_all(_erp_db()), mock.patch.object(scaffolding, "stock", return_value={"stock": [
                {"material": "Cuplock Vertical 3m", "available": 120, "on_site": 30}], "note": "n"}):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cuplock"}, new_state())
        self.assertEqual(out["scaffolding"]["stock"][0]["available"], 120)


class ConstructionErpSecondSourceTests(Base):
    def test_erp_added_only_when_it_holds_stock(self):
        with patch_all(_erp_db(ledger=[{"project_id": 1, "item_id": 7, "q": "12", "last_in": "2026-12-01"}])):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cement opc", "project": "Sangam"},
                         new_state())
        self.assertEqual(out["construction_erp"]["items"][0]["stores"][0]["on_hand"], 12)
        with patch_all(_erp_db()):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cement opc"}, new_state())
        self.assertNotIn("construction_erp", out)

    def test_erp_keeps_its_own_role_rule(self):
        with patch_all(_erp_db(ledger=[{"project_id": 1, "item_id": 7, "q": "12"}])):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "cement opc"}, new_state())
        self.assertNotIn("construction_erp", out)        # no ERP role: the ERP part is left out
        self.assertIn("items", out["highrise"])           # HighRise: all access

    def test_stock_low_falls_back_to_erp_buffers(self):
        self.hr.rows = {k: v for k, v in HR_ROWS.items() if k != "[dbo].[ReorderLevel]"}
        with patch_all(_erp_db(ledger=[{"project_id": 1, "item_id": 7, "q": "250"}])):
            out = ss.run(scope("AR000143"), "1", "stock_low", {"project": "Sangam"}, new_state())
        self.assertEqual(out["source"], "Construction ERP")
        self.assertEqual(out["low"][0]["zone"], "RED")


if __name__ == "__main__":
    unittest.main()
