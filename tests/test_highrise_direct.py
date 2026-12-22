"""highrise_direct: the read-only guard and the MCP fallback (no server needed)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import highrise_direct as H  # noqa: E402
import mcp_client  # noqa: E402


class Guard(unittest.TestCase):
    def ok(self, sql):
        self.assertTrue(H.check_select(sql))

    def bad(self, sql):
        with self.assertRaises(H.HighRiseError, msg=sql):
            H.check_select(sql)

    def test_selects_pass(self):
        self.ok("SELECT TOP 10 * FROM dbo.ItemMaster")
        self.ok("with x as (select 1 a) select a from x;")
        self.ok("SELECT N'update; drop' AS t, [Delete Flag] FROM dbo.T -- insert")
        self.ok("SELECT updated_at, created_by FROM dbo.T")

    def test_writes_refused(self):
        for sql in ("UPDATE dbo.T SET a = 1", "DELETE FROM dbo.T", "SELECT * INTO #x FROM dbo.T",
                    "SELECT 1; DROP TABLE dbo.T", "EXEC sp_who", "WITH x AS (SELECT 1 a) DELETE FROM dbo.T",
                    "SELECT * FROM OPENROWSET('a','b','c')", "TRUNCATE TABLE dbo.T", "", "  ;  ",
                    "SELECT 1 /* */; SHUTDOWN", "WAITFOR DELAY '00:00:10'", "SET NOCOUNT ON"):
            self.bad(sql)


class Fallback(unittest.TestCase):
    def test_mcp_when_not_configured(self):
        with mock.patch.object(H, "configured", return_value=False), \
                mock.patch.object(mcp_client, "call_tool", return_value={"rows": []}) as ct:
            self.assertEqual(H.call("highrise_query", {"sql": "SELECT 1", "database": "X"}), {"rows": []})
            ct.assert_called_once()

    def test_direct_when_configured(self):
        with mock.patch.object(H, "configured", return_value=True), \
                mock.patch.object(H, "query", return_value={"rows": [[1]]}) as q:
            self.assertEqual(H.call("highrise_query", {"sql": "SELECT 1", "database": "X", "limit": 5}),
                             {"rows": [[1]]})
            q.assert_called_once_with("SELECT 1", "X", 5)


if __name__ == "__main__":
    unittest.main()
