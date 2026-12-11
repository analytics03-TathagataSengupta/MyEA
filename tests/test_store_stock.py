import unittest
from unittest import mock

import features
import tasks
from features import purchase
from features import store_stock as ss
from tests.fake import FakeDB, new_state, patch_all, scope

PROJECTS = [{"id": 1, "code": "SANGAM", "name": "New Kolkata Sangam"},
            {"id": 2, "code": "TRIVENI", "name": "New Kolkata Triveni"}]
ITEMS = [{"id": 7, "code": "CEM-OPC53", "name": "Cement OPC 53 grade", "category": "Cement", "uom": "BAG"},
         {"id": 8, "code": "CEM-PPC", "name": "Cement PPC", "category": "Cement", "uom": "BAG"}]


def _projects(sql):
    low = sql.lower()
    if "%triveni%" in low:
        return PROJECTS[1:]
    if "%sangam%" in low:
        return PROJECTS[:1]
    if "%nowhere%" in low:
        return []
    return PROJECTS


def _db(roles=None, items=ITEMS, buffers=None):
    return FakeDB({
        "construction_erp.user_roles": roles or [],
        "FROM construction_erp.projects": _projects,
        "FROM construction_erp.items": items,
        "FROM construction_erp.stock_buffers": buffers if buffers is not None else [
            {"project_id": 1, "item_id": 7, "target_qty": 900, "code": "CEM-OPC53", "name": "Cement OPC 53 grade",
             "uom": "BAG"},
            {"project_id": 1, "item_id": 8, "target_qty": 30, "code": "CEM-PPC", "name": "Cement PPC", "uom": "BAG"}],
        "FROM construction_erp.stock_ledger": [
            {"project_id": 1, "item_id": 7, "q": "250.000", "last_in": "2026-12-08 11:00:00",
             "last_issue": "2026-12-10 09:30:00"},
            {"project_id": 1, "item_id": 8, "q": "40.000"}],
        "FROM construction_erp.po_lines": lambda sql: (
            [{"project_id": 1, "item_id": 7, "q": "500"}] if "GROUP BY" in sql else
            [{"project_id": 1, "item_id": 7, "po_no": "PO/26/101", "open_qty": "500.000", "status": "ISSUED",
              "promised_date": "2026-12-14", "vendor_eta": "2026-12-16"}]),
        "FROM construction_erp.requisitions": [{"id": 55, "project_id": 1, "item_id": 7, "qty": "300",
                                                "required_by": "2026-12-20", "status": "APPROVED"}],
        "FROM construction_erp.transfers": [],
        "material_stock_opening": [{"materials_name": "Cuplock Vertical 3m"}],
    })


def _nobody():
    s = scope("AR009999")
    s.me.update(department="Human Resource", designation="Executive")
    return s


PIPE = {"visible": "all purchase tasks", "tasks": [
    {"task_id": 4001, "material": "Cement OPC 53", "project": "NEW KOLKATA - SANGAM", "qty": 2000, "unit": "BAG",
     "stage": "PO to Delivery", "po_no": "PO-9", "po_delivery_date": "18 Dec 2026", "with": "Someone"}],
    "not_listed": 0}


class StoreStockTests(unittest.TestCase):
    def test_registered(self):
        self.assertIn("store_stock", [m.NAME for m in features.modules()])
        with patch_all(_db()):
            names = [t["name"] for t in features.tools_for(scope("AR000143"))]
        self.assertIn("stock_check", names)
        self.assertIn("stock_low", names)

    def test_stock_check_quantities_and_whats_coming(self):
        db = _db()
        with patch_all(db), mock.patch.object(purchase, "purchase_list", return_value=PIPE) as pl:
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cement opc", "project": "Sangam"},
                         new_state())
        pl.assert_called_once()
        first = out["erp"]["items"][0]
        self.assertEqual(first["code"], "CEM-OPC53")                 # best fuzzy match first
        self.assertEqual(first["unit"], "BAG")
        store = first["stores"][0]
        self.assertEqual((store["store"], store["on_hand"], store["zone"]), ("SANGAM", 250, "RED"))
        self.assertEqual(store["last_receipt"], "08 Dec 2026")
        self.assertEqual(store["last_issue"], "10 Dec 2026")
        self.assertEqual(store["open_pos"][0]["due"], "16 Dec 2026")  # later of promised and vendor ETA
        self.assertEqual(store["open_indents"][0]["indent"], 55)
        self.assertIn("project=1", out["erp"]["portal"])
        self.assertEqual(out["purchase_fms"]["open_tasks"][0]["po_no"], "PO-9")
        self.assertNotIn("with", out["purchase_fms"]["open_tasks"][0])
        self.assertNotIn("scaffolding", out)

    def test_no_match(self):
        with patch_all(_db(items=[])), mock.patch.object(purchase, "purchase_list",
                                                         return_value={"tasks": [], "visible": "x"}):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "unobtainium"}, new_state())
        self.assertIn("no_match", out["erp"])
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):
                ss.run(scope("AR000143"), "1", "stock_check", {"material": "'"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                ss.run(scope("AR000143"), "1", "stock_low", {"project": "nowhere"}, new_state())

    def test_access_refusals(self):
        with patch_all(_db()), mock.patch.object(purchase, "purchase_list", return_value=PIPE):
            out = ss.run(_nobody(), "1", "stock_check", {"material": "cement"}, new_state())
            self.assertIn("refused", out["erp"])
            self.assertIn("purchase_fms", out)                         # its own portal rule still applies
            with self.assertRaises(tasks.ScopeError):
                ss.run(_nobody(), "1", "stock_low", {}, new_state())
        with patch_all(_db(roles=[{"role": "STORE", "project_id": 2}])), \
                mock.patch.object(purchase, "purchase_list", return_value=PIPE):
            with self.assertRaises(tasks.ScopeError):
                ss.run(_nobody(), "1", "stock_check", {"material": "cement", "project": "Sangam"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                ss.run(_nobody(), "1", "stock_low", {"project": "Sangam"}, new_state())

    def test_stock_low(self):
        with patch_all(_db()):
            out = ss.run(scope("AR000143"), "1", "stock_low", {"project": "Sangam"}, new_state())
            none = None
        with patch_all(_db(buffers=[])):
            none = ss.run(scope("AR000143"), "1", "stock_low", {"project": "Sangam"}, new_state())
        self.assertEqual(out["red"], 1)
        self.assertEqual(out["green"], 1)
        self.assertEqual(out["low"][0]["to_order"], 150)            # 900 - 250 - 500
        self.assertIn("No reorder levels", none["note"])

    def test_scaffolding_material_adds_central_stock(self):
        from features import scaffolding
        with patch_all(_db(items=[])), mock.patch.object(purchase, "purchase_list", return_value=PIPE), \
                mock.patch.object(scaffolding, "stock", return_value={"stock": [
                    {"material": "Cuplock Vertical 3m", "available": 120, "on_site": 30}], "note": "n"}):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cuplock"}, new_state())
        self.assertEqual(out["scaffolding"]["stock"][0]["available"], 120)

    def test_erp_not_readable_falls_back(self):
        def deny(sql):
            raise RuntimeError("Error executing tool run_query: You do not have access to the database "
                               "'construction_erp'.")
        db = FakeDB({"construction_erp": deny, "material_stock_opening": []})
        with patch_all(db), mock.patch.object(purchase, "purchase_list", return_value=PIPE):
            out = ss.run(scope("AR000143"), "1", "stock_check", {"material": "cement", "project": "Sangam"},
                         new_state())
            low = ss.run(scope("AR000143"), "1", "stock_low", {"project": "Sangam"}, new_state())
        self.assertFalse(out["erp"]["available"])
        self.assertEqual(out["purchase_fms"]["open_tasks"][0]["task_id"], 4001)
        self.assertFalse(low["available"])


if __name__ == "__main__":
    unittest.main()
