import unittest
from unittest import mock

import attachments
import features
import tasks
from features import drawings as dr
from tests.fake import FakeDB, new_state, patch_all, scope

PROJECTS = [{"id": 1, "code": "SANGAM", "name": "New Kolkata Sangam"},
            {"id": 2, "code": "TRIVENI", "name": "New Kolkata Triveni"}]
DRAWINGS = [  # newest first per number, as the SQL orders them
    {"id": 31, "project_id": 1, "project_code": "SANGAM", "number": "STR-T4-SL-01", "title": "T4 slab 5th floor",
     "revision": "C", "status": "GFC", "received_on": "2026-12-01", "file_url": "erp/drawings/2026/12/ab12cd34_T4_slab.pdf",
     "consultant": "SDA", "wbs_name": "Tower 4"},
    {"id": 20, "project_id": 1, "project_code": "SANGAM", "number": "STR-T4-SL-01", "title": "T4 slab 5th floor",
     "revision": "B", "status": "SUPERSEDED", "received_on": "2026-10-01",
     "file_url": "erp/drawings/2026/10/0000aaaa_T4_slab.pdf"},
]


def _drawings(sql):
    s = " ".join(sql.split())
    rows = DRAWINGS
    if "d.id = 31" in s:
        rows = DRAWINGS[:1]
    elif "d.id = 20" in s:
        rows = DRAWINGS[1:]
    elif "d.id =" in s:
        rows = []
    if "d.revision = 'B'" in s:
        rows = DRAWINGS[1:]
    return rows


def _db(roles=None, drawings=_drawings):
    return FakeDB({
        "construction_erp.user_roles": roles or [],
        "FROM construction_erp.projects": lambda sql: [p for p in PROJECTS if f"%{p['code'].lower()}%" in sql.lower()]
        or ([] if "like" in sql.lower() else PROJECTS),
        "FROM construction_erp.transmittals": [{"drawing_id": 31, "to_party": "L&T site", "sent_on": "2026-12-02"}],
        "GROUP BY p.code": [{"project": "SANGAM", "status": "GFC", "n": 4}],
        "FROM construction_erp.drawings": drawings,
    })


def _nobody(code="AR009999"):
    s = scope(code)
    s.me.update(department="Human Resource", designation="Executive")
    return s


class DrawingTests(unittest.TestCase):
    def test_registered(self):
        self.assertIn("drawings", [m.NAME for m in features.modules()])
        with patch_all(_db()):
            names = [t["name"] for t in features.tools_for(scope("AR000143"))]
        self.assertIn("drawing_search", names)
        self.assertIn("drawing_send", names)

    def test_roles_mirror_erp_rbac(self):
        self.assertEqual(dr.derived_roles("Civil", "Sr. Manager"), {"SITE_ENGINEER", "PROJECT_HEAD"})
        self.assertEqual(dr.derived_roles("Store", "Store Keeper"), {"STORE"})
        self.assertEqual(dr.derived_roles("Civil", "Helper"), set())
        with patch_all(_db(roles=[{"role": "STORE", "project_id": 2}])):
            self.assertEqual(dr.visible_project_ids(_nobody()), {2})
            self.assertIsNone(dr.visible_project_ids(scope("AR000143")))          # Civil engineer: all
            self.assertIsNone(dr.visible_project_ids(_nobody("AR000063")))        # ERP admin
        with patch_all(_db()):
            self.assertEqual(dr.visible_project_ids(_nobody()), set())

    def test_search_latest_first_superseded_marked(self):
        db = _db()
        with patch_all(db):
            latest = dr.run(scope("AR000143"), "1", "drawing_search", {"text": "T4 slab' OR 1=1"}, new_state())
            every = dr.run(scope("AR000143"), "1", "drawing_search", {"text": "T4 slab", "latest_only": False},
                           new_state())
            overview = dr.run(scope("AR000143"), "1", "drawing_search", {}, new_state())
        self.assertEqual([d["id"] for d in latest["drawings"]], [31])
        self.assertTrue(latest["drawings"][0]["latest"])
        self.assertEqual(latest["drawings"][0]["last_transmittal"], "L&T site on 02 Dec 2026")
        self.assertEqual([d["id"] for d in every["drawings"]], [31, 20])
        self.assertTrue(every["drawings"][1]["superseded"])
        self.assertIn("register", overview)
        self.assertFalse(any("1=1" in q or "'T4 slab'" in q for q in db.queries))

    def test_refusals(self):
        with patch_all(_db()):
            with self.assertRaises(tasks.ScopeError):
                dr.run(_nobody(), "1", "drawing_search", {"text": "slab"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                dr.run(_nobody(), "1", "drawing_send", {"id": 31}, new_state())
        with patch_all(_db(roles=[{"role": "STORE", "project_id": 2}])):
            with self.assertRaises(tasks.ScopeError) as e:
                dr.run(_nobody(), "1", "drawing_search", {"text": "slab", "project": "Sangam"}, new_state())
            self.assertIn("not one you have", str(e.exception))
            with self.assertRaises(tasks.ScopeError):
                dr.run(_nobody(), "1", "drawing_send", {"id": 31}, new_state())

    def test_no_match(self):
        with patch_all(_db(drawings=[])):
            out = dr.run(scope("AR000143"), "1", "drawing_search", {"text": "nothing"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                dr.run(scope("AR000143"), "1", "drawing_send", {"id": 99}, new_state())
        self.assertEqual(out["count"], 0)

    def test_send_current_gfc(self):
        st = new_state()
        with patch_all(_db()), mock.patch.object(attachments, "fetch",
                                                 return_value=(b"%PDF", "ab12cd34_T4_slab.pdf", "application/pdf")) as f:
            out = dr.run(scope("AR000143"), "1", "drawing_send", {"number": "STR-T4-SL-01"}, st)
        f.assert_called_once_with("construction_erp", "erp/drawings/2026/12/ab12cd34_T4_slab.pdf")
        self.assertEqual(out["attached"], "T4_slab_revC.pdf")
        self.assertEqual(st["files"], [(b"%PDF", "T4_slab_revC.pdf", "application/pdf")])

    def test_send_superseded_only_when_asked(self):
        with patch_all(_db()), mock.patch.object(attachments, "fetch", return_value=(b"x", "0000aaaa_T4_slab.pdf",
                                                                                     "application/pdf")):
            out = dr.run(scope("AR000143"), "1", "drawing_send", {"number": "STR-T4-SL-01", "revision": "B"},
                         new_state())
        self.assertIn("SUPERSEDED", out["warning"])

    def test_too_large_gives_link(self):
        st = new_state()
        with patch_all(_db()), mock.patch.object(attachments, "fetch",
                                                 side_effect=attachments.AttachmentError("The file is 40 MB")):
            out = dr.run(scope("AR000143"), "1", "drawing_send", {"id": 31}, st)
        self.assertEqual(st["files"], [])
        self.assertIn("workspace.alcoverealty.in/planning/drawings?project=1", out["portal"])

    def test_erp_not_readable(self):
        def deny(sql):
            raise RuntimeError("Your role does not permit reading 'construction_erp.drawings'.")
        with patch_all(FakeDB({"construction_erp": deny})):
            out = dr.run(scope("AR000143"), "1", "drawing_search", {"text": "slab"}, new_state())
        self.assertFalse(out["available"])
        self.assertIn("/planning/drawings", out["note"])


if __name__ == "__main__":
    unittest.main()
