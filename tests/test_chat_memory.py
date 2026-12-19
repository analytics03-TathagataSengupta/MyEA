import sqlite3
import time
import unittest
from unittest import mock

import chat_memory
import config
import store


class _B:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class ChatMemory(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        p = mock.patch.object(store, "conn", lambda: db)
        p.start()
        self.addCleanup(p.stop)
        self.db = db

    def _ex(self, key, q, a, ago_days=0):
        t = time.time() - ago_days * 86400
        self.db.execute("INSERT INTO history (phone, at, role, text) VALUES (?, ?, 'user', ?)", (key, t, q))
        self.db.execute("INSERT INTO history (phone, at, role, text) VALUES (?, ?, 'assistant', ?)", (key, t + 1, a))

    def test_search_own_history_only_newest_first(self):
        self._ex("911", "WO 362 status", "WO 362 is at P13 with Yashaswi", ago_days=5)
        self._ex("911", "my checklist today", "3 open", ago_days=1)
        self._ex("922", "WO 362 status", "someone else's answer")
        r = chat_memory.search("911", "wo 362", days=30)
        self.assertEqual(r["found"], 1)
        self.assertIn("P13", r["exchanges"][0]["answer"])
        r = chat_memory.search("911", "", days=30)
        self.assertEqual([e["asked"] for e in r["exchanges"]], ["my checklist today", "WO 362 status"])
        self.assertEqual(chat_memory.search("911", "", days=2)["found"], 1)

    def test_notes_written_first_time_then_every_n(self):
        self._ex("911", "Amar ajker check list done kore dao", "Done: 3 items")
        calls = []

        def create(**kw):
            calls.append(kw)
            return _B(stop_reason="end_turn", content=[_B(type="text", text="- Writes Benglish; daily checklist")])
        client = _B(messages=_B(create=create))
        import assistant
        with mock.patch.object(assistant, "_anthropic", lambda: client), \
                mock.patch.object(config, "CHAT_PROFILES", True), mock.patch.object(config, "PROFILE_EVERY", 3):
            chat_memory.after_exchange("911", "Ritu", wait=True)          # first: no notes yet -> write
            self.assertIn("Benglish", chat_memory.notes("911"))
            chat_memory.after_exchange("911", "Ritu", wait=True)          # n=2: not due
            self.assertEqual(len(calls), 1)
            chat_memory.after_exchange("911", "Ritu", wait=True)          # n=3: due
            self.assertEqual(len(calls), 2)
        self.assertIn("Amar ajker", calls[0]["messages"][0]["content"])
        self.assertIn("Never include phone numbers", calls[0]["system"])

    def test_off_switch_and_failure_is_quiet(self):
        with mock.patch.object(config, "CHAT_PROFILES", False):
            chat_memory.after_exchange("911", "x", wait=True)
        self.assertEqual(chat_memory.notes("911"), "")
        self._ex("911", "q", "a")
        import assistant
        with mock.patch.object(assistant, "_anthropic", side_effect=RuntimeError("401")), \
                mock.patch.object(config, "CHAT_PROFILES", True):
            chat_memory.after_exchange("911", "x", wait=True)              # must not raise
        self.assertEqual(chat_memory.notes("911"), "")

    def test_lifetime_by_default_and_limit_when_set(self):
        self._ex("911", "old", "old", ago_days=1000)
        self._ex("911", "recent", "recent", ago_days=60)
        with mock.patch.object(config, "HISTORY_KEEP_DAYS", 0):
            store.prune_history()                                  # lifetime: nothing deleted
            self.assertEqual(chat_memory.search("911", "", days=5000)["found"], 2)
        with mock.patch.object(config, "HISTORY_KEEP_DAYS", 90):
            store.prune_history()
            self.assertEqual(chat_memory.search("911", "", days=90)["found"], 1)

    def test_notes_reach_the_model_and_tool_uses_own_key(self):
        import assistant
        import tasks
        from tests import fake
        self._ex("911", "WO 362 status", "At P13")
        seen = []
        replies = iter([
            _B(stop_reason="tool_use", content=[_B(type="tool_use", id="t1", name="chat_history",
                                                    input={"query": "362"})]),
            _B(stop_reason="tool_use", content=[_B(type="tool_use", id="t2", name="reply",
                                                    input={"text": "Same as Monday: P13.", "language": "en"})]),
        ])

        class _Msgs:
            def create(self, **kw):
                seen.append(kw)
                return next(replies)
        with fake.patch_all(fake.FakeDB()), mock.patch.object(assistant, "_anthropic",
                                                              lambda: _B(beta=_B(messages=_Msgs()))):
            scope = tasks.Scope({"emp_code": "AR000143", "name": "Ritu"}, {"AR000143"})
            ans = assistant.answer(scope, "same as last time?", [], phone="911", hist_key="911",
                                   notes="- usually asks about WO 362")
        self.assertIn("usually asks about WO 362", seen[0]["messages"][0]["content"])
        res = [b for b in seen[1]["messages"][-1]["content"] if b.get("type") == "tool_result"][0]
        self.assertIn("At P13", res["content"])
        self.assertEqual(ans.text, "Same as Monday: P13.")


if __name__ == "__main__":
    unittest.main()
