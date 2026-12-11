import sqlite3
import time
import unittest
from unittest import mock

import bot
import config
import store


class LanguageAsk(unittest.TestCase):
    def test_detects(self):
        for t, want in [("Bangla te bolo na baba", "bn"), ("reply in Hindi please", "hi"),
                        ("hindi me batao", "hi"), ("English e bolo", "en"), ("বাংলায় বলো", "bn"),
                        ("What is pending today", None), ("Labour creation task id 190", None)]:
            self.assertEqual(bot._asked_language(t), want, t)


class LoopGuard(unittest.TestCase):
    """Runs on a throwaway in-memory log, never the real state/assistant.db."""

    def setUp(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        p = mock.patch.object(store, "conn", lambda: db)
        p.start()
        self.addCleanup(p.stop)

    def test_counts_recent_replies_only(self):
        now = time.time()
        for i in range(3):
            store.claim_message(f"k{i}", "9100", "x", "text")
            store.finish_message(f"k{i}", outcome="replied")
        store.claim_message("old", "9100", "x", "text")
        store.finish_message("old", outcome="replied")
        store.conn().execute("UPDATE messages_log SET received_at = ? WHERE wa_key = 'old'", (now - 3600,))
        self.assertEqual(store.replies_since("9100", 600), 3)
        self.assertEqual(store.replies_since("9200", 600), 0)

    def test_ignore_phones(self):
        config.IGNORE_PHONES.add("9300")
        try:
            bot.handle_message({"chat": {"kind": "user", "phone": "+9300"}, "waKey": "z1", "text": "hi"})
            self.assertEqual([m for m in store.recent_messages(10) if m["wa_key"] == "z1"], [])
        finally:
            config.IGNORE_PHONES.discard("9300")


if __name__ == "__main__":
    unittest.main()
