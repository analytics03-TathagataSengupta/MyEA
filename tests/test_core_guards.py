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


class OwnerSwitches(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        p = mock.patch.object(store, "conn", lambda: db)
        p.start()
        self.addCleanup(p.stop)

    def test_pause_and_jobs_off(self):
        self.assertIsNone(store.paused_until())
        store.put(store.PAUSE_KEY, time.time() + 600)
        self.assertTrue(store.paused_until())
        store.put(store.PAUSE_KEY, time.time() - 1)
        self.assertIsNone(store.paused_until())
        store.put(store.JOBS_OFF_KEY, ["checklist_nudge"])
        self.assertEqual(store.jobs_off(), {"checklist_nudge"})

    def test_owner(self):
        with mock.patch.object(config, "OWNER_CODES", {"AR000001"}), \
                mock.patch.object(config, "ADMIN_PHONES", {"919000000000"}):
            self.assertTrue(bot.is_owner({"emp_code": "AR000001"}, "1"))
            self.assertTrue(bot.is_owner({"emp_code": "AR000002", "aliases": ["AR000001"]}, "1"))
            self.assertTrue(bot.is_owner({"emp_code": "AR000009"}, "+919000000000"))
            self.assertFalse(bot.is_owner({"emp_code": "AR000009"}, "1"))

    def test_scheduler_skips_jobs_off(self):
        import features
        import scheduler
        ran = []
        job = features.Job("t_job", lambda now: True, lambda now: ran.append(1))
        with mock.patch.object(features, "jobs", lambda: [job]):
            store.put(store.JOBS_OFF_KEY, ["t_job"])
            scheduler._tick()
            self.assertEqual(ran, [])
            store.put(store.JOBS_OFF_KEY, [])
            scheduler._tick()
            self.assertEqual(ran, [1])


class McpRateRetry(unittest.TestCase):
    def test_retries_short_rate_limit_only(self):
        import mcp_client
        calls = []

        def raw(tok, name, args):
            calls.append(1)
            if len(calls) == 1:
                raise mcp_client.MCPError("Rate limit reached (60/min). Try again in 2s.")
            return {"ok": True}
        with mock.patch.object(mcp_client, "_tool_call_raw", raw), \
                mock.patch.object(mcp_client, "_access_token", lambda: "t"), \
                mock.patch.object(mcp_client.time, "sleep", lambda s: None):
            self.assertEqual(mcp_client.call_tool("run_query", {}), {"ok": True})
            self.assertEqual(len(calls), 2)

            def hourly(tok, name, args):
                raise mcp_client.MCPError("Rate limit reached (2000/hour). Try again in 1800s.")
            with mock.patch.object(mcp_client, "_tool_call_raw", hourly):
                with self.assertRaises(mcp_client.MCPError):
                    mcp_client.call_tool("run_query", {})


class LongAnswersAndFastMode(unittest.TestCase):
    def test_long_text_splits_on_lines_and_keeps_everything(self):
        import whatsapp
        text = "\n".join(f"• Task {i}: due 18:00" for i in range(600))
        sent = []
        with mock.patch.object(whatsapp, "_send", lambda body, key, priority="normal": sent.append((body, key)) or {"ok": 1}):
            whatsapp.send_text("91", text, "k1", reply_to="w1")
        self.assertGreater(len(sent), 1)
        self.assertEqual(sent[0][0].get("replyToWaKey"), "w1")
        self.assertNotIn("replyToWaKey", sent[1][0])
        self.assertEqual(len({k for _, k in sent}), len(sent))           # distinct idempotency keys
        joined = "\n".join(b["text"].split("\n", 1)[1] for b, _ in sent)
        self.assertEqual(joined.count("• Task"), 600)
        with mock.patch.object(whatsapp, "_send", lambda body, key, priority="normal": sent.append((body, key))):
            sent.clear()
            whatsapp.send_text("91", "short", "k2")
            self.assertEqual(sent[0][0]["text"], "short")

    def test_answers_jump_the_shared_number_queue(self):
        """The number also carries every app's notifications: a person's answer
        (every part of it) is sent with priority high, a plain send is not."""
        import whatsapp

        class R:
            status_code, content = 202, b"{}"

            def json(self):
                return {}
        posted = []
        with mock.patch.object(whatsapp.config, "WA_TOKEN", "t"), \
                mock.patch("whatsapp.requests.post", lambda url, json, headers, timeout: posted.append(json) or R()):
            whatsapp.send_text("91", "\n".join("x" * 50 for _ in range(200)), "k1", priority="high")
            whatsapp.send_text("91", "notice", "k2")
        self.assertGreater(len(posted), 2)
        self.assertTrue(all(b.get("priority") == "high" for b in posted[:-1]))
        self.assertNotIn("priority", posted[-1])

    def test_fast_mode_falls_back_to_standard(self):
        import anthropic
        import assistant
        calls = []

        class _M:
            def create(self, **kw):
                calls.append(kw.get("speed"))
                if kw.get("speed") == "fast":
                    raise anthropic.RateLimitError("fast busy", response=mock.Mock(status_code=429, headers={}),
                                                   body=None)
                return "ok"
        client = type("C", (), {"beta": type("B", (), {"messages": _M()})()})()
        with mock.patch.object(assistant, "_anthropic", lambda: client), \
                mock.patch.object(config, "CLAUDE_SPEED", "fast"), \
                mock.patch.object(assistant, "_fast_off_until", [0.0]):
            self.assertEqual(assistant._call(model="m"), "ok")
            self.assertEqual(calls, ["fast", None])
            self.assertEqual(assistant._call(model="m"), "ok")          # resting: standard straight away
            self.assertEqual(calls, ["fast", None, None])


if __name__ == "__main__":
    unittest.main()
