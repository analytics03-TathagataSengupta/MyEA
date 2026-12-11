"""features/fms_flowchart.py offline: name matching, engine and hard-coded FMS
charts, several FMS in one PDF, unknown names. Fixtures are the live New Task
Creation (fms_id 17, version 6) rows read on 11-Dec-2026, trimmed."""

import unittest

from tests.fake import FakeDB, new_state, patch_all, scope

import features.fms_flowchart as F

CATALOG = [
    {"fms_id": 17, "fms_key": "new_task_creation_fms", "title": "FMS - NEW TASK CREATION / MODIFICATION",
     "menu_group": "New Task Creation/Modification FMS", "status": "published"},
    {"fms_id": 20, "fms_key": "ba_sangam", "title": "FMS - CONSOLIDATED BUDGET VS ACTUAL - SANGAM",
     "menu_group": "Consolidated Budget Actual", "status": "published"},
    {"fms_id": 21, "fms_key": "fms_boq", "title": "FMS - PREPARATION OF BOQ", "menu_group": "BOQ & ESTIMATION FMS",
     "status": "published"},
    {"fms_id": 22, "fms_key": "fms_boq_it", "title": "FMS - PREPARATION OF BOQ FOR IT",
     "menu_group": "BOQ & ESTIMATION FMS", "status": "published"},
    {"fms_id": 23, "fms_key": "fms_boq_triveni_cam", "title": "FMS - PREPARATION OF BOQ - NEW KOLKATA TRIVENI CAM",
     "menu_group": "BOQ & ESTIMATION FMS", "status": "published"},
    {"fms_id": 24, "fms_key": "fms_estimation", "title": "FMS - ESTIMATION", "menu_group": "BOQ & ESTIMATION FMS",
     "status": "published"},
    {"fms_id": 25, "fms_key": "wo_new_amendment_requisition_all_project",
     "title": "FMS - NEW WO / AMENDMENT REQUISITION - ALL PROJECT", "menu_group": "Work Order", "status": "published"},
    {"fms_id": 26, "fms_key": "wo_new_amendment_requisition_triveni_cam",
     "title": "FMS - NEW WO / AMENDMENT REQUISITION - NEW KOLKATA TRIVENI CAM", "menu_group": "Work Order",
     "status": "published"},
    {"fms_id": 27, "fms_key": "new_labour_creation_fms", "title": "FMS - NEW LABOUR CREATION",
     "menu_group": "New Labour Creation FMS", "status": "published"},
    {"fms_id": 28, "fms_key": "new_material_creation_fms", "title": "FMS - NEW MATERIAL CREATION",
     "menu_group": "New Material Creation FMS", "status": "published"},
    {"fms_id": 29, "fms_key": "new_material_creation_triveni_fms",
     "title": "FMS - NEW MATERIAL CREATION - NEW KOLKATA TRIVENI - CAM", "menu_group": "x", "status": "published"},
    {"fms_id": 30, "fms_key": "labour_material_modification_merge",
     "title": "FMS - LABOUR / MATERIAL MODIFICATION / MERGE", "menu_group": "x", "status": "published"},
    {"fms_id": 31, "fms_key": "fms_purchase_full_process",
     "title": "FMS - PURCHASE/PO RECTIFICATION/CANCELLATION/PO TO DELIVERY/MATERIAL RATE APPROVAL",
     "menu_group": "Purchase FMS", "status": "published"},
    {"fms_id": 32, "fms_key": "fms_overhead_details_sangam", "title": "FMS - OVERHEAD DETAILS -SANGAM",
     "menu_group": "Overhead Details Sangam", "status": "published"},
    {"fms_id": 33, "fms_key": "sales_collection_fms", "title": "Sales Collection", "menu_group": "Sales Collection FMS",
     "status": "draft"},
]

NTC_DEF = [{"fms_id": "17", "fms_key": "new_task_creation_fms", "title": "FMS - NEW TASK CREATION / MODIFICATION",
            "status": "published", "current_version": "6", "raise_open": "0", "raise_modes": "manual,form",
            "tracker_config": '{"doer_maps": {"proposer": {"label": "Proposer (P2)"}, "doer": {"label": "Doer (P5)"}}}'}]


def _s(code, sort, typ, title, tat="1.00", unit="days", rule="fixed", ref=None, prim=None, sec=None):
    return {"fms_id": "17", "version": "6", "step_code": code, "sort": str(sort), "type": typ, "title": title,
            "tat_value": tat, "tat_unit": unit, "deadline_rule": "after_previous", "doer_rule": rule,
            "doer_ref": ref, "primary_emp_code": prim, "secondary_emp_codes": sec, "is_view": "1"}


NTC_STEPS = [
    _s("Done", 99, "stop", "Done", tat=None),
    _s("P1", 1, "start", "PROPOSAL FOR NEW TASK CREATION / MODIFICATION", rule="raiser"),
    _s("P2", 2, "decision", "REVIEW AND CREATE UNLOCK SHEET", "2.00", rule="project", ref="proposer"),
    _s("P3", 3, "decision", "IS NEW TASK CREATION / MODIFICATION DATA CORRECT? (Excel)", "16.00", "hours",
       prim="AR000260", sec="AR001603"),
    _s("P3A", 4, "decision", "IS THE REPORT CORRECT? (Hard Copy)", "3.00", "hours", prim="AR000425", sec="AR000260"),
    _s("P4", 5, "process", "TAKE ACTION TO UNLOCK THE GROUP (ERP)", prim="AR000262", sec="AR001603"),
    _s("P5", 6, "process", "TAKE ACTION ON NEW TASK CREATION / MODIFICATION (ERP)", rule="project", ref="doer"),
    _s("P6", 7, "process", "TAKE ACTION TO LOCK THE GROUP (ERP)", prim="AR000262", sec="AR001603"),
    _s("P7", 8, "decision", "CHECK-IS NEW TASK CREATION/MODIFICATION DONE CORRECTLY", "2.00",
       prim="AR000262", sec="AR001603"),
]


def _e(f, t, b=None):
    return {"fms_id": 17, "from_step": f, "to_step": t, "branch": b, "condition_json": None, "priority": 0}


NTC_EDGES = [_e("P1", "P2", "Yes"), _e("P2", "P1", "No"), _e("P2", "P3", "Yes"), _e("P3", "P2", "No"),
             _e("P3", "P3A", "Yes"), _e("P3A", "P3", "No"), _e("P3A", "P4", "Yes"), _e("P4", "P5", "Yes"),
             _e("P5", "P7"), _e("P6", "Done"), _e("P7", "P5", "NO"), _e("P7", "P6", "Yes")]


def _d(step, label, to, counts, remark=0, sort=0):
    return {"fms_id": 17, "step_code": step, "label": label, "to_step": to, "counts_as": counts,
            "needs_remark": remark, "sort": sort}


NTC_DECS = [_d("P1", "Cancel", None, "cancel", 1, 1), _d("P1", "Yes", "P2", "yes"),
            _d("P2", "No", "P1", "no", 1, 1), _d("P2", "Yes", "P3", "yes"), _d("P3", "No", "P2", "no", 1, 1),
            _d("P3", "Yes", "P3A", "yes"), _d("P3A", "No", "P3", "no", 1, 1), _d("P3A", "Yes", "P4", "yes"),
            _d("P4", "Yes", "P5", "yes"), _d("P7", "NO", "P5", "no", 1), _d("P7", "Yes", "P6", "yes", 0, 1)]

NTC_PDS = [{"fms_id": 17, "step_code": "P2", "project_name": p, "doer_source": "person", "doer_ref": None,
            "primary_emp_code": c, "secondary_emp_codes": None}
           for p, c in (("ALCOVE DUETS", "AR002154"), ("ALCOVE ESTATE", "AR001324"), ("THE CALYX", "AR001324"),
                        ("ALL LOT - SUNDARVAN", "AR001575"))] + \
          [{"fms_id": 17, "step_code": "P5", "project_name": p, "doer_source": "person", "doer_ref": None,
            "primary_emp_code": "AR001026", "secondary_emp_codes": None} for p in ("ALCOVE DUETS", "THE CALYX")]

PEOPLE = [{"Emp_Code": c, "n": n, "d": d} for c, n, d in (
    ("AR000260", "Tapas Kumar Pal", "Executive"), ("AR000262", "Soumendra Nath Das", "Data Entry Operator"),
    ("AR001603", "Backup Person", "Executive"), ("AR000425", "Checker Person", "Manager"),
    ("AR001324", "Proposer One", "Manager"), ("AR002154", "Proposer Duets", "Manager"),
    ("AR001575", "Proposer Sundarvan", "Manager"), ("AR001026", "Doer One", "Engineer"),
    ("AR000623", "Subrata Das", "Sales Manager"), ("AR002208", "Anuradha Bag", "Sales Manager"),
    ("AR002213", "Jayent Lal Barman", "Deputy Manager"), ("AR001635", "Gourab Chakraborty", "Manager"),
    ("AR000345", "Sonu Kumar Yadav", "Supervisor"))]


def routes(extra=None):
    r = dict(extra or {})
    r.update({
        "fms_step_decision": NTC_DECS,
        "fms_step_project_doer": NTC_PDS,
        "from alcovedb_2024.fms_step ": NTC_STEPS,
        "fms_edge": NTC_EDGES,
        "fms_definition_access": [{"fms_id": 17, "emp_code": "AR000260"}],
        "fms_signed_copy": [],
        "employee_master": PEOPLE,
        "where fms_key in": NTC_DEF,
        "from alcovedb_2024.fms_definition": CATALOG,
    })
    return r


class Base(unittest.TestCase):
    def setUp(self):
        F._CATALOG.update(at=0.0, rows=None)

    def run_tool(self, names, db=None):
        db = db or FakeDB(routes())
        st = new_state()
        with patch_all(db):
            out = F.run(scope("AR000143"), "919999999999", "flowchart_fms", {"fms": names}, st)
        return out, st, db


class Matching(Base):
    def test_user_phrases(self):
        db = FakeDB(routes())
        with patch_all(db):
            cat = F.catalog()
            cases = {
                "budget actual sangam": "ba_sangam",
                "Give me flowchart of budget actual sangam": "ba_sangam",
                "Mujhe boq ka flowchart do": "fms_boq",
                "Preparation of boq flowchart do": "fms_boq",
                "FMS - NEW WO/AMENDMENT REQUISITION - ALL PROJECT": "wo_new_amendment_requisition_all_project",
                "FMS WO all project": "wo_new_amendment_requisition_all_project",
                "NEW TASK CREATION/MODIFICATION": "new_task_creation_fms",
                "FMS new task creation": "new_task_creation_fms",
                "new labour": "new_labour_creation_fms",
                "new material": "new_material_creation_fms",
                "FMS Labour material modifications merge": "labour_material_modification_merge",
                "material rate approval": "fms_purchase_full_process:rate",
                "sales collection": "sales_collection",
                "scaffolding": "scaffolding",
                "new_task_creation_fms": "new_task_creation_fms",
            }
            for q, want in cases.items():
                how, got = F.resolve(q, cat)
                self.assertEqual(how, "ok", q)
                self.assertEqual(got["key"], want, q)

    def test_ambiguous_and_unknown(self):
        db = FakeDB(routes())
        with patch_all(db):
            cat = F.catalog()
            how, got = F.resolve("budget actual", cat)
            self.assertEqual(how, "ok")          # only Sangam has budget+actual in this catalogue
            how, got = F.resolve("sangam", cat)
            self.assertEqual(how, "choose")
            self.assertEqual({e["key"] for e in got}, {"ba_sangam", "fms_overhead_details_sangam",
                                                        "sales_collection"})
            self.assertEqual(F.resolve("xyzzy plugh", cat)[0], "none")
            self.assertEqual(F.resolve("मुझे", cat)[0], "none")

    def test_draft_replaced_by_legacy(self):
        db = FakeDB(routes())
        with patch_all(db):
            keys = {e["key"] for e in F.catalog()}
        self.assertNotIn("sales_collection_fms", keys)
        self.assertIn("sales_collection", keys)


class EngineChart(Base):
    def test_model(self):
        db = FakeDB(routes())
        with patch_all(db):
            defs = F.read_engine(["new_task_creation_fms"])
            names = F.people({"AR000260", "AR001603", "AR002154", "AR001324", "AR001575"})
        items = F.arrange(F.engine_model(defs["new_task_creation_fms"], None, names))
        order = [i["code"] for i in items]
        self.assertEqual(order, ["_START", "P1", "P2", "P3", "P3A", "P4", "P5", "P7", "P6", "Done"])
        by = {i["code"]: i for i in items}
        self.assertEqual(by["P2"]["type"], "decision")
        self.assertIn("Tapas Kumar Pal (Executive)", by["P3"]["who"])
        self.assertIn("backup: Backup Person", by["P3"]["who"])
        self.assertEqual(by["P3"]["tat"], "16 hours from reaching this step")
        self.assertIn("Proposer (P2) map", by["P2"]["who"])
        self.assertTrue(any("ALCOVE ESTATE, THE CALYX: Proposer One" in x for x in by["P2"]["annex"]))
        self.assertTrue(by["P1"]["tat"].startswith("As & when required"))
        self.assertIn("Tapas Kumar Pal", by["P1"]["who"])        # the raiser list
        kinds = {(b[0], b[1], b[2]) for b in by["P1"]["branches"]}
        self.assertIn(("Cancel", "cancel", None), kinds)
        self.assertIn(("No", "no", "P1"), {(b[0], b[1], b[2]) for b in by["P2"]["branches"]})
        self.assertIn(("", "plain", "P7"), {(b[0], b[1], b[2]) for b in by["P5"]["branches"]})

    def test_pdf(self):
        out, st, db = self.run_tool(["new task creation"])
        self.assertEqual(len(st["files"]), 1)
        data, fname, mime = st["files"][0]
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(mime, "application/pdf")
        self.assertIn("NEW TASK CREATION", fname)
        self.assertEqual(out["flowcharts"][0]["steps"], 8)
        self.assertIn("not the signed copy", out["note"])
        self.assertTrue(all(q.lstrip().upper().startswith("SELECT") for q in db.queries))


class LegacyChart(Base):
    def test_sales_collection(self):
        out, st, _ = self.run_tool(["sales collection"])
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
        self.assertEqual(out["flowcharts"][0]["fms_key"], "sales_collection")
        self.assertEqual(out["flowcharts"][0]["steps"], 4)
        names = {"AR000623": "Subrata Das (Sales Manager)"}
        items = F.arrange(F.legacy_model(F.LEGACY["sales_collection"], names))
        p3 = next(i for i in items if i["code"] == "P3")
        self.assertEqual({(b[1], b[2]) for b in p3["branches"]}, {("yes", "STOP"), ("no", "P4")})

    def test_scaffolding(self):
        out, st, _ = self.run_tool(["scaffolding"])
        self.assertTrue(st["files"][0][0].startswith(b"%PDF"))
        self.assertEqual(out["flowcharts"][0]["steps"], 5)


class Multi(Base):
    def test_several_in_one_pdf(self):
        out, st, _ = self.run_tool(["FMS new task creation, sales collection", "scaffolding"])
        self.assertEqual(len(st["files"]), 1)
        self.assertEqual([f["fms_key"] for f in out["flowcharts"]],
                         ["new_task_creation_fms", "sales_collection", "scaffolding"])
        self.assertIn("+2 more", st["files"][0][1])

    def test_unknown_or_ambiguous_makes_no_pdf(self):
        out, st, _ = self.run_tool(["new task creation", "sangam", "qwerty zz"])
        self.assertEqual(st["files"], [])
        self.assertEqual(out["not_found"], ["qwerty zz"])
        self.assertEqual(out["need_choice"][0]["asked"], "sangam")
        self.assertEqual(out["understood"][0]["fms_key"], "new_task_creation_fms")

    def test_tool_is_for_everyone(self):
        import features
        t = next(t for t in F.TOOLS if t["name"] == "flowchart_fms")
        self.assertEqual(t["who"], "all")
        for mod in features.modules():
            if mod is not F:
                self.assertFalse({x["name"] for x in mod.TOOLS} & {"flowchart_fms"})


if __name__ == "__main__":
    unittest.main()
