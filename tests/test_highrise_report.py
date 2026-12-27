import unittest
from unittest import mock

import features
import highrise_reports as R
import tasks
from features import highrise_report as F
from tests.fake import FakeDB, patch_all, scope


class HighRiseReport(unittest.TestCase):
    def test_full_access_only(self):
        with patch_all(FakeDB()):
            names = {t["name"] for t in features.tools_for(scope("AR001716"))}
        self.assertNotIn("highrise_workflow_report", names)

    def test_builders_clean_input(self):
        sql, tables = R.summary("person", project="sangam'; DROP TABLE x --", waiting_for="yss")
        self.assertNotIn("DROP TABLE", sql.replace("LIKE '%DROP%'", ""))
        self.assertNotIn("'; ", sql)
        self.assertIn("LIKE '%sangam%'", sql)
        with self.assertRaises(R.ReportError):
            R.summary("salary")
        self.assertIn("TOP 1000", R.pending(limit=99999)[0])
        self.assertIn("-365, GETDATE()", R.activity(days=10000)[0])
        for name, fn in R.REPORTS.items():
            s = fn()[0].lower()
            for bad in ("password", "mobile", "email", "rate", "amount"):
                self.assertNotIn(bad, s, (name, bad))

    def test_mcp_first_then_direct(self):
        mcp = mock.MagicMock(spec=["call_tool"])
        mcp.call_tool.return_value = {"columns": ["workflow", "pending"], "rows": [["WO Approval", 7]]}
        with mock.patch.dict("sys.modules", {"mcp_client": mcp}):
            rows, _, src = F.fetch("summary", {"group_by": "workflow"})
        self.assertEqual((src, rows), ("mcp", [{"workflow": "WO Approval", "pending": 7}]))
        self.assertEqual(mcp.call_tool.call_args[0][0], "highrise_workflow_summary")
        mcp.call_tool.side_effect = RuntimeError("down")
        with mock.patch.dict("sys.modules", {"mcp_client": mcp}), \
             mock.patch.object(F.highrise_direct, "configured", return_value=True), \
             mock.patch.object(F.highrise_direct, "rows", return_value=[{"workflow": "PO", "pending": 2}]) as r:
            rows, _, src = F.fetch("summary", {"group_by": "workflow"})
        self.assertEqual(src, "direct")
        self.assertIn("GROUP BY grp", r.call_args[0][0])

    def test_run_totals(self):
        with mock.patch.object(F, "fetch", return_value=([{"pending": 3}, {"pending": 4}], False, "mcp")):
            out = F.run(scope("AR002251"), "91", "highrise_workflow_report", {"report": "summary"}, {})
        self.assertEqual(out["total_pending"], 7)
        with self.assertRaises(tasks.ScopeError):
            F.run(scope("AR002251"), "91", "highrise_workflow_report", {"report": "salary"}, {})


if __name__ == "__main__":
    unittest.main()
