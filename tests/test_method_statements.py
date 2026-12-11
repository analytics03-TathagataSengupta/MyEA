import base64
import unittest

import features
import tasks
from features import method_statements as ms
from tests.fake import FakeDB, new_state, patch_all, scope

ROWS = [
    {"id": 131, "project_name": "All Projects", "building": "Non Tower", "sub_2": "Civil", "name_of_methodology": "RCC SLAB CUTTING",
     "methodology_identification_no": "MS-0116", "has_pdf": 1, "status": "Active", "time_stamp": "2026-12-10T10:51:55"},
    {"id": 100, "project_name": "All Projects", "building": "Non Tower", "sub_2": "Civil", "name_of_methodology": "RCC SLAB CUTTING",
     "methodology_identification_no": "MS-0116", "has_pdf": 1, "status": "Active", "time_stamp": "2026-10-01T10:00:00"},
]


def _db():
    return FakeDB({
        "TO_BASE64(attachment)": [{"b64": base64.b64encode(b"%PDF-1.4 x").decode()}],
        "OCTET_LENGTH(attachment)": [{"id": 131, "attachment_fileName": "116.pdf", "size": 10}],
        "GROUP BY project_name": [{"project_name": "All Projects", "building": "Non Tower", "n": 2}],
        "FROM alcovedb_2024.project_method_statements": ROWS,
    })


class MethodStatementTests(unittest.TestCase):
    def test_tools_only_for_the_portal_list(self):
        self.assertIn("method_statements", [m.NAME for m in features.modules()])
        with patch_all(_db()):
            yes = [t["name"] for t in features.tools_for(scope("AR000143"))]
            no = [t["name"] for t in features.tools_for(scope("AR009999"))]
            with self.assertRaises(tasks.ScopeError):
                ms.run(scope("AR009999"), "1", "method_statement_send", {"id": 131}, new_state())
        self.assertIn("method_statement_search", yes)
        self.assertNotIn("method_statement_search", no)

    def test_search_latest_revision_and_safe_sql(self):
        db = _db()
        with patch_all(db):
            out = ms.run(scope("AR000143"), "1", "method_statement_search", {"q": "slab' OR 1=1 --"}, new_state())
            allr = ms.run(scope("AR000143"), "1", "method_statement_search", {"q": "slab", "all_revisions": True}, new_state())
            proj = ms.run(scope("AR000143"), "1", "method_statement_search", {}, new_state())
        self.assertEqual([r["id"] for r in out["method_statements"]], [131])
        self.assertEqual(allr["count"], 2)
        self.assertNotIn("'slab'", db.queries[0])
        self.assertNotIn("1=1", db.queries[0])
        self.assertIn("projects", proj)

    def test_send_pdf(self):
        st = new_state()
        with patch_all(_db()):
            out = ms.run(scope("AR000143"), "1", "method_statement_send", {"id": 131}, st)
        self.assertEqual(out["attached"], "116.pdf")
        self.assertEqual(st["files"][0], (b"%PDF-1.4 x", "116.pdf", "application/pdf"))


if __name__ == "__main__":
    unittest.main()
