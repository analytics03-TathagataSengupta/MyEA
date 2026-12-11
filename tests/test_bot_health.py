import os
import sqlite3
import unittest
from datetime import datetime
from unittest import mock

import actions
import config
import features.bot_health as h
import features.owner_admin as oa
import store
import tasks
import whatsapp

LOCAL = datetime(2026, 12, 11, 15, 0)                       # Friday 15:00 IST
NOW = LOCAL.replace(tzinfo=tasks.TZ).timestamp()
OK_STATUS = {"status": "active", "connected": True, "connectedSince": "2026-12-11T06:00:00Z"}
OK_HEALTH = {"connected": True, "queue": {"size": 0, "oldestSeconds": None}}


class HealthBase(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        self.db = db
        self.sent = []
        self.status = dict(OK_STATUS)
        self.health = dict(OK_HEALTH)
        self.now = NOW
        import worker
        for p in (mock.patch.object(store, "conn", lambda: db),
                  mock.patch.object(config, "OWNER_CODES", {"AR000001"}),
                  mock.patch.object(config, "ADMIN_PHONES", {"919000000001"}),
                  mock.patch.object(oa, "_now_ts", lambda: self.now),
                  mock.patch.object(actions, "employee", lambda c: {"code": c, "wa": "919000000002"}),
                  mock.patch.object(whatsapp, "number_status", lambda: self._status()),
                  mock.patch.object(whatsapp, "number_health", lambda: self.health),
                  mock.patch.object(whatsapp, "send_text",
                                    lambda to, text, key="", **k: self.sent.append((to, text, key))),
                  mock.patch.object(worker, "status", lambda: {"running": True, "last_ok": self.now,
                                                               "last_error": None}),
                  mock.patch.dict(os.environ, {"BOT_HEALTH_ALERTS": "", "BOT_DAILY_DIGEST": ""})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("BOT_HEALTH_ALERTS")
        os.environ.pop("BOT_DAILY_DIGEST")
        self.log(NOW - 600, "replied")                       # a recent message: not quiet

    def _status(self):
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def log(self, at, outcome, detail="", name="Ravi", key=None):
        self.db.execute("INSERT INTO messages_log (wa_key, received_at, phone, name, emp_code, kind, text_in, "
                        "outcome, detail) VALUES (?,?,?,?,?,?,?,?,?)",
                        (key or f"k{at}{outcome}{detail}", at, "918000000000", name, "AR000143", "text", "hi",
                         outcome, detail))

    def texts(self):
        return [t for _, t, _ in self.sent]


class HealthWatch(HealthBase):
    def test_all_good_sends_nothing(self):
        self.assertEqual(h.watch_run(LOCAL), 0)
        self.assertEqual(self.sent, [])

    def test_owner_phones(self):
        self.assertEqual(oa.owner_phones(), ["919000000001", "919000000002"])

    def test_disconnected_alert_dedupe_and_recovery(self):
        self.status = {"status": "active", "connected": False, "disconnectedSince": "2026-12-11T09:00:00Z"}
        self.assertEqual(h.watch_run(LOCAL), 1)
        self.assertEqual(len(self.sent), 2)                  # both owners
        self.assertIn("Linked devices", self.sent[0][1])
        self.assertIn("not connected", self.sent[0][1])
        self.sent.clear()
        self.now = NOW + 600                                 # 10 min later, still down: no repeat
        self.assertEqual(h.watch_run(LOCAL), 0)
        self.assertEqual(self.sent, [])
        self.now = NOW + 3700                                # an hour later: once again
        h.watch_run(LOCAL.replace(hour=16, minute=1))
        self.assertEqual(len(self.sent), 2)
        self.sent.clear()
        self.status = dict(OK_STATUS)                        # connected again: one recovery line
        self.now = NOW + 4300
        h.watch_run(LOCAL.replace(hour=16, minute=11))
        self.assertIn("Back to normal: not connected", self.texts()[0])
        self.sent.clear()
        h.watch_run(LOCAL.replace(hour=16, minute=21))
        self.assertEqual(self.sent, [])

    def test_short_blip_not_alerted(self):
        self.status = {"status": "active", "connected": False, "disconnectedSince": "2026-12-11T09:28:00Z"}
        self.assertEqual(h.watch_run(LOCAL), 0)              # down 2 min

    def test_relink_required(self):
        self.status = {"status": "relink_required", "connected": False}
        h.watch_run(LOCAL)
        self.assertIn("relink_required", self.texts()[0])
        self.assertIn("Linked devices", self.texts()[0])

    def test_gateway_unreachable(self):
        self.status = whatsapp.GatewayError("Gateway 502 bad gateway")
        h.watch_run(LOCAL)
        self.assertIn("not reachable", self.texts()[0])

    def test_reconnects(self):
        for i in range(5):
            self.status = dict(OK_STATUS, connectedSince=f"2026-12-11T09:{10 + i}:00Z")
            self.now = NOW + i * 600
            h.watch_run(LOCAL)
        self.assertTrue(any("reconnected 4 times" in t for t in self.texts()))

    def test_errors_late_stuck_loop(self):
        for i in range(3):
            self.log(NOW - 100 - i, "error", detail=f"boom {i}")
        self.log(NOW - 200, "replied", detail="lang en, arrived 25 min late")
        self.log(NOW - 210, "skipped", detail="too old: reached the bot 40 min ago (bot was down?)")
        self.log(NOW - 15 * 60, "processing")
        self.log(NOW - 300, "silent", detail="loop guard: 12+ replies in 10 min", name="HR Bot")
        self.assertEqual(h.watch_run(LOCAL), 4)
        t = self.texts()[0]
        self.assertIn("3 messages failed", t)
        self.assertIn("1 arrived 10+ min late", t)
        self.assertIn("1 skipped as too old", t)
        self.assertIn("stuck", t)
        self.assertIn("HR Bot", t)
        self.assertIn("IGNORE_PHONES", t)
        self.assertNotIn("918000000000", t)

    def test_quiet_in_working_hours_only(self):
        self.db.execute("DELETE FROM messages_log")
        self.log(NOW - 3 * 3600, "replied")
        h.watch_run(LOCAL)
        self.assertIn("No message has reached the bot", self.texts()[0])
        self.sent.clear()
        self.db.execute("DELETE FROM kv")
        h.watch_run(LOCAL.replace(hour=21))                  # evening: fine
        h.watch_run(datetime(2026, 12, 13, 15, 0))           # Sunday: fine
        h.watch_run(LOCAL.replace(hour=11))                  # 11:00: < 2 h into the day
        self.assertEqual(self.sent, [])

    def test_poller_down(self):
        import worker
        with mock.patch.object(worker, "status", lambda: {"running": False}):
            h.watch_run(LOCAL)
        self.assertIn("poller is not running", self.texts()[0])

    def test_flag_off(self):
        self.status = {"status": "relink_required"}
        with mock.patch.dict(os.environ, {"BOT_HEALTH_ALERTS": "0"}):
            self.assertEqual(h.watch_run(LOCAL), 0)
            self.assertFalse(h.JOBS[0].when(LOCAL))
        self.assertEqual(self.sent, [])
        self.assertTrue(h.JOBS[0].when(LOCAL))               # default on

    def test_failed_send_retried_next_slot(self):
        self.status = {"status": "relink_required"}
        with mock.patch.object(whatsapp, "send_text", mock.Mock(side_effect=RuntimeError("down"))):
            h.watch_run(LOCAL)
        self.assertEqual(store.get(h.ALERTED_KEY) or {}, {})
        h.watch_run(LOCAL)
        self.assertEqual(len(self.sent), 2)

    def test_slot_key(self):
        self.assertEqual(h._slot(LOCAL.replace(minute=7)), h._slot(LOCAL.replace(minute=0)))
        self.assertNotEqual(h._slot(LOCAL.replace(minute=10)), h._slot(LOCAL.replace(minute=9)))


class Digest(HealthBase):
    def test_digest(self):
        y = NOW - 86400
        self.log(y, "replied")
        self.log(y + 1, "replied")
        self.log(y + 2, "silent")
        self.log(y + 3, "error")
        self.assertEqual(h.digest_run(LOCAL.replace(hour=9, minute=0)), 2)
        t = self.texts()[0]
        self.assertIn("4 messages from 1 people: 2 answered, 1 silent, 0 skipped, 1 errors", t)
        self.assertIn("Thu 10 Dec", t)
        dj = h.JOBS[1]
        self.assertTrue(dj.when(LOCAL.replace(hour=9, minute=30)))
        self.assertFalse(dj.when(LOCAL))
        with mock.patch.dict(os.environ, {"BOT_DAILY_DIGEST": "0"}):
            self.assertFalse(dj.when(LOCAL.replace(hour=9)))


if __name__ == "__main__":
    unittest.main()
