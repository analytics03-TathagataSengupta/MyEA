import sqlite3
import time
import unittest
from datetime import datetime
from unittest import mock

import config
import features
import features.owner_admin as m
import store
import tasks
from tests.fake import FakeDB, new_state, scope

OWNER_PHONE = "919000000001"
PHONE = "919999999999"
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=tasks.TZ).timestamp()
OWNER = scope("AR000001", "Owner")
OTHER = scope("AR000143", "Staff", all_access=True)


def mem_store(test):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for p in (mock.patch.object(store, "conn", lambda: db),
              mock.patch.object(config, "OWNER_CODES", {"AR000001"}),
              mock.patch.object(config, "ADMIN_PHONES", {OWNER_PHONE}),
              mock.patch.object(m, "_now_ts", lambda: NOW),
              mock.patch.object(tasks, "_q", FakeDB().q),       # other modules' `who` rules read the DB
              mock.patch.object(tasks, "names_for", lambda codes: {c: f"Name {c}" for c in codes})):
        p.start()
        test.addCleanup(p.stop)
    return db


def log(db, at, outcome, code="AR000143", text="my pending tasks", detail="", phone="918000000000",
        name="WA Name", key=None):
    db.execute("INSERT INTO messages_log (wa_key, received_at, phone, name, emp_code, kind, text_in, outcome, detail)"
               " VALUES (?,?,?,?,?,?,?,?,?)", (key or f"k{at}{outcome}{phone}", at, phone, name, code, "text",
                                                text, outcome, detail))


class OwnerAccess(unittest.TestCase):
    def setUp(self):
        self.db = mem_store(self)

    def test_tools_only_for_owner(self):
        names = {t["name"] for t in features.tools_for(OWNER)}
        self.assertTrue({"owner_bot_stats", "owner_usage_today", "owner_prepare_pause", "owner_prepare_resume",
                         "owner_jobs", "owner_prepare_job_switch"} <= names)
        self.assertFalse(any(n.startswith("owner_") for n in {t["name"] for t in features.tools_for(OTHER)}))
        alias = scope("AR000777", "Owner alt")
        alias.me["aliases"] = ["AR000001"]
        self.assertTrue(m._who(alias))

    def test_refused_for_non_owner(self):
        for tool in ("owner_bot_stats", "owner_usage_today", "owner_prepare_pause", "owner_jobs"):
            with self.assertRaises(tasks.ScopeError):
                features.run_tool(OTHER, PHONE, tool, {}, new_state())
            with self.assertRaises(tasks.ScopeError):            # run() re-checks too
                m.run(OTHER, PHONE, tool, {"minutes": 5}, new_state())

    def test_admin_phone_is_owner_in_run(self):
        out = m.run(OTHER, OWNER_PHONE, "owner_usage_today", {}, new_state())
        self.assertEqual(out["people"], 0)


class Stats(unittest.TestCase):
    def setUp(self):
        self.db = mem_store(self)

    def test_bot_stats_today(self):
        log(self.db, NOW - 3600, "replied")
        log(self.db, NOW - 3000, "replied", code="AR000200", text="send PDF report", phone="918000000002")
        log(self.db, NOW - 2000, "silent", detail="model: no question here", text="x" * 300)
        log(self.db, NOW - 1000, "error", detail="Timeout talking to Claude")
        log(self.db, NOW - 900, "silent", code=None, detail="not an active employee", phone="917000000000")
        log(self.db, NOW - 90000, "replied")                    # yesterday: not counted today
        out = m.run(OWNER, PHONE, "owner_bot_stats", {"period": "today"}, new_state())
        self.assertEqual((out["in"], out["answered"], out["silent"], out["errors"], out["unique_users"]),
                         (5, 2, 2, 1, 3))
        self.assertEqual(out["top_askers"][0], {"name": "Name AR000143", "count": 3})
        self.assertIn({"name": "checklist / tasks", "count": 3}, out["top_themes"])
        ex = out["unanswered_examples"][0]["message"]
        self.assertLessEqual(len(ex), m.TRIM)
        self.assertEqual(out["error_examples"][0]["why"], "Timeout talking to Claude")
        self.assertNotIn("918000000000", repr(out))             # no phone numbers
        y = m.run(OWNER, PHONE, "owner_bot_stats", {"period": "yesterday"}, new_state())
        self.assertEqual(y["in"], 1)
        with self.assertRaises(tasks.ScopeError):
            m.bot_stats("decade")

    def test_usage_today(self):
        log(self.db, NOW - 300, "replied")
        log(self.db, NOW - 200, "silent")
        log(self.db, NOW - 100, "replied", code="AR000200", phone="918000000002")
        out = m.run(OWNER, PHONE, "owner_usage_today", {}, new_state())
        self.assertEqual(out["people"], 2)
        self.assertEqual(out["users"][0]["name"], "Name AR000143")
        self.assertEqual((out["users"][0]["messages"], out["users"][0]["answered"]), (2, 1))


class PauseAndJobs(unittest.TestCase):
    def setUp(self):
        self.db = mem_store(self)

    def _confirm(self, actor="AR000001", phone=PHONE):
        p = store.get("pending." + PHONE)
        return features.execute(p["action"], p["params"], actor, phone)

    def test_pause_resume(self):
        with self.assertRaises(tasks.ScopeError):
            m.run(OWNER, PHONE, "owner_prepare_pause", {}, new_state())
        out = m.run(OWNER, PHONE, "owner_prepare_pause", {"minutes": 60}, new_state())
        self.assertEqual(out["status"], "awaiting_confirmation")
        self.assertIsNone(store.get(store.PAUSE_KEY))           # nothing before YES
        with mock.patch.object(time, "time", lambda: NOW):
            self.assertIn("Paused", self._confirm())
        self.assertAlmostEqual(store.get(store.PAUSE_KEY), NOW + 3600)
        m.run(OWNER, PHONE, "owner_prepare_pause", {"until_resumed": True}, new_state())
        self._confirm()
        self.assertEqual(store.get(store.PAUSE_KEY), m.FOREVER)
        self.assertTrue(store.paused_until())
        m.run(OWNER, PHONE, "owner_prepare_resume", {}, new_state())
        self.assertIn("Resumed", self._confirm())
        self.assertIsNone(store.paused_until())
        self.assertEqual(m.run(OWNER, PHONE, "owner_prepare_resume", {}, new_state())["status"], "not_paused")

    def test_action_rechecks_owner(self):
        m.run(OWNER, PHONE, "owner_prepare_pause", {"minutes": 5}, new_state())
        p = store.get("pending." + PHONE)
        with mock.patch.object(config, "OWNER_CODES", set()):
            self.assertIn("Not saved", features.execute(p["action"], p["params"], "AR000001", PHONE))
        self.assertIsNone(store.get(store.PAUSE_KEY))

    def test_jobs_list_and_switch(self):
        out = m.run(OWNER, PHONE, "owner_jobs", {}, new_state())
        names = {j["name"]: j for j in out["jobs"]}
        self.assertIn("checklist_nudge", names)
        self.assertEqual(names["bot_health_watch"]["env_flag"], "BOT_HEALTH_ALERTS")
        self.assertEqual(names["checklist_nudge"]["last_run"], "never")
        with self.assertRaises(tasks.ScopeError):
            m.run(OWNER, PHONE, "owner_prepare_job_switch", {"name": "nothing_like_it", "state": "off"}, new_state())
        out = m.run(OWNER, PHONE, "owner_prepare_job_switch", {"name": "nudge", "state": "off"}, new_state())
        self.assertIn("checklist_nudge", out["summary"])
        self.assertEqual(store.jobs_off(), set())
        self._confirm()
        self.assertEqual(store.jobs_off(), {"checklist_nudge"})
        self.assertTrue(m.list_jobs()["jobs"][[j.name for j in features.jobs()].index("checklist_nudge")]
                        ["switched_off_here"])
        m.run(OWNER, PHONE, "owner_prepare_job_switch", {"name": "all", "state": "off"}, new_state())
        self._confirm()
        self.assertEqual(store.jobs_off(), {"*"})
        m.run(OWNER, PHONE, "owner_prepare_job_switch", {"name": "pc_morning_list", "state": "on"}, new_state())
        self._confirm()
        off = store.jobs_off()
        self.assertNotIn("*", off)
        self.assertNotIn("pc_morning_list", off)
        self.assertIn("checklist_nudge", off)
        m.run(OWNER, PHONE, "owner_prepare_job_switch", {"name": "all", "state": "on"}, new_state())
        self._confirm()
        self.assertEqual(store.jobs_off(), set())

    def test_scheduler_honours_switch(self):
        import scheduler
        ran = []
        job = features.Job("checklist_nudge", lambda now: True, lambda now: ran.append(1))
        with mock.patch.object(features, "jobs", lambda: [job]):
            store.put(store.JOBS_OFF_KEY, m._new_off("checklist_nudge", False, set(), ["checklist_nudge"]))
            scheduler._tick()
            self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()
