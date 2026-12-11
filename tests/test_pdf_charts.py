import unittest

import pdf_report


class Charts(unittest.TestCase):
    def test_every_kind_builds_and_bad_spec_is_skipped(self):
        specs = [{"type": t, "title": t, "labels": ["A", "B", "C"],
                  "series": [{"name": "x", "values": [1, 2, None]}, {"name": "y", "values": [3, "4"]}]}
                 for t in ("bar", "hbar", "stacked", "line", "pie")]
        specs += [{"type": "bar", "labels": [], "series": []}, {"type": "bar", "labels": ["a"], "series": "junk"}]
        pdf = pdf_report.build("T", sections=[{"heading": "h", "charts": specs,
                                               "table": {"columns": ["a"], "rows": [[1]]}}])
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIsNone(pdf_report.chart({"type": "bar", "labels": [], "series": []}, 400))


if __name__ == "__main__":
    unittest.main()
