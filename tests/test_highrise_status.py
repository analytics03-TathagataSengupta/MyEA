import unittest
from unittest import mock

import features
import tasks
from features import highrise_status as H
from tests.fake import FakeDB, patch_all, scope


class HighRiseStatus(unittest.TestCase):
    def test_offered_to_everyone(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(scope("AR001716"))}
        self.assertIn("highrise_status", names)

    def test_number_only_goes_into_sql(self):
        seen = []
        with mock.patch.object(H.highrise_direct, "configured", return_value=True), \
             mock.patch.object(H.highrise_direct, "rows", side_effect=lambda sql, db, limit: seen.append(sql) or []):
            out = H.status("po", "PO 18189'; DROP TABLE x --", "sangam'--")
        self.assertEqual(out["found"], 0)
        self.assertIn("h.PO_No = 18189 OR h.PO_SrNo = 18189", seen[0])
        self.assertNotIn("DROP", seen[0])
        self.assertNotIn("'--", seen[0])
        self.assertIn("LIKE '%sangam%'", seen[0])

    def test_no_rates_or_contacts_selected(self):
        seen = []
        with mock.patch.object(H.highrise_direct, "configured", return_value=True), \
             mock.patch.object(H.highrise_direct, "rows", side_effect=lambda sql, db, limit: seen.append(sql) or []):
            for k in H.KINDS:
                H.status(k, "5")
        sql = " ".join(seen).lower()
        for bad in ("rate", "amount", "mobile", "phone", "email", "address", "gstn", "pan"):
            self.assertNotRegex(sql, rf"\b\w*\.{bad}\w*\b")

    def test_unknown_kind_and_no_number(self):
        with self.assertRaises(tasks.ScopeError):
            H.status("salary", "1")
        with mock.patch.object(H.highrise_direct, "configured", return_value=True):
            with self.assertRaises(tasks.ScopeError):
                H.status("po", "abc")


if __name__ == "__main__":
    unittest.main()
