import unittest

import features
import features.my_team as m
import tasks
from tests.fake import FakeDB, new_state, patch_all, scope

ME = scope("AR000143", "Ritu Das", codes=["AR000143", "AR000200"], is_hod=True)
PERSONAL = ("Contact_number", "Whatsapp", "Email_ID_Personal", "Date_of_Birth", "Address", "Emergency",
            "AADHAR", "PAN_CARD", "Salary", "UAN")


class MyTeamTest(unittest.TestCase):
    def test_tools(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(ME)}
        self.assertTrue({"team_whoami", "team_reportees", "team_directory"} <= names)

    def test_whoami(self):
        db = FakeDB({"Employee_Master": [{"Emp_Code": "AR000143", "name": "Ritu Das", "Designation": "Engineer",
                                          "Department": "Civil", "Company": "Alcove", "Location": "Kolkata",
                                          "hod_code": "AR000050", "hod": "Big Boss", "rdoer_code": "",
                                          "rdoer": None, "rm_code": "AR000050", "rm": "Big Boss"}]})
        with patch_all(db):
            out = m.run(ME, "91", "team_whoami", {}, new_state())
        self.assertEqual(out["emp_code"], "AR000143")
        self.assertEqual(out["hod"], "Big Boss (AR000050)")
        self.assertNotIn("reporting_doer", out)
        self.assertEqual(out["people_they_may_ask_about"], 1)
        for p in PERSONAL:
            self.assertNotIn(p.lower(), db.queries[0].lower())

    def test_reportees_two_levels(self):
        def rows(sql):
            if "IN ('AR000143')" in sql:
                return [{"Emp_Code": "AR000200", "name": "Amit", "Designation": "SE", "Department": "Civil",
                         "hod": "AR000143", "rdoer": "", "rm": "AR000143"}]
            if "IN ('AR000200')" in sql:
                return [{"Emp_Code": "AR000300", "name": "Bina", "Designation": "JE", "Department": "Civil",
                         "hod": "AR000200", "rdoer": "", "rm": ""},
                        {"Emp_Code": "AR000143", "name": "Ritu Das", "hod": "AR000200"}]   # loop: ignored
            return [{"Emp_Code": "AR000200", "name": "Amit"}]
        db = FakeDB({"FROM alcovedb_2024.Employee_Master e": rows, "Employee_Master": rows})
        with patch_all(db):
            out = m.reportees(ME, "me", 2)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["direct"], 1)
        a, b = out["people"]
        self.assertEqual(a["reports_via"], "HOD, reporting manager")
        self.assertTrue(a["tasks_visible"])
        self.assertEqual(b["level"], 2)
        self.assertEqual(b["under"], "Amit")
        self.assertFalse(b["tasks_visible"])
        self.assertIn("note_tasks", out)
        self.assertIn("INACTIVE", db.queries[0])

    def test_reportees_of_someone_outside_scope_refused(self):
        with patch_all(FakeDB()), self.assertRaises(tasks.ScopeError):
            m.reportees(ME, "AR000999", 1)

    def test_directory_official_only(self):
        db = FakeDB({"Employee_Master": [
            {"Emp_Code": "AR000400", "name": "Atriz Roy", "Designation": "Manager", "Department": "Sales",
             "official_mobile": "9830011111", "official_email": "atriz@alcoverealty.in", "hod": "X"},
            {"Emp_Code": "AR000401", "name": "Atriz Roy Two", "official_mobile": " ", "official_email": None}]})
        with patch_all(db):
            out = m.run(ME, "91", "team_directory", {"name": "Atriz roy"}, new_state())
        sql = db.queries[0]
        self.assertIn("Mobile_Official", sql)
        self.assertIn("Email_ID_Official", sql)
        for p in PERSONAL:
            self.assertNotIn(p.lower(), sql.lower())
        self.assertIn("LIKE '%Atriz%roy%'", sql)
        a, b = out["people"]
        self.assertEqual(a["official_mobile"], "9830011111")
        self.assertIsNone(b["official_mobile"])
        self.assertIn("personal numbers are not shared", b["note"])

    def test_directory_input_sanitised(self):
        db = FakeDB({"Employee_Master": [{"Emp_Code": "AR000400", "name": "A"}]})
        with patch_all(db):
            m.directory("Ab' OR 1=1 --")
            self.assertNotIn("'1", db.queries[0].split("LIKE")[1])
            with self.assertRaises(tasks.ScopeError):
                m.directory("a")


if __name__ == "__main__":
    unittest.main()
