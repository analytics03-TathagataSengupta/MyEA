import io
import sqlite3
import unittest
import zipfile
from unittest import mock

import bot
import config
import file_reader
import store


def _mem_store(test):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    p = mock.patch.object(store, "conn", lambda: db)
    p.start()
    test.addCleanup(p.stop)


class FileReader(unittest.TestCase):
    def test_pdf_and_image_become_blocks(self):
        blocks, s = file_reader.blocks(b"%PDF-1.4 x", "bill.pdf", "application/pdf")
        self.assertEqual(blocks[0]["type"], "document")
        self.assertEqual(blocks[0]["source"]["media_type"], "application/pdf")
        blocks, s = file_reader.blocks(b"\x89PNG....", "a.png", "image/png")
        self.assertEqual(blocks[0]["type"], "image")

    def test_big_photo_is_shrunk(self):
        from PIL import Image
        im = Image.effect_noise((3000, 3000), 100).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        self.assertGreater(len(buf.getvalue()), file_reader.MAX_IMAGE_BYTES)
        blocks, _ = file_reader.blocks(buf.getvalue(), "site.png", "image/png")
        self.assertEqual(blocks[0]["source"]["media_type"], "image/jpeg")

    def test_text_kinds(self):
        b, _ = file_reader.blocks(b"a,b\n1,2\n", "x.csv", "text/csv")
        self.assertIn("1 | 2", b[0]["text"])
        import openpyxl
        wb = openpyxl.Workbook()
        wb.active.append(["Item", "Qty"])
        wb.active.append(["Cement", 50])
        buf = io.BytesIO()
        wb.save(buf)
        b, _ = file_reader.blocks(buf.getvalue(), "s.xlsx", "")
        self.assertIn("Cement | 50", b[0]["text"])
        d = io.BytesIO()
        with zipfile.ZipFile(d, "w") as z:
            z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                       'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Hello site</w:t></w:r></w:p>'
                       '</w:body></w:document>')
        b, _ = file_reader.blocks(d.getvalue(), "n.docx", "")
        self.assertIn("Hello site", b[0]["text"])

    def test_unknown_and_empty(self):
        with self.assertRaises(file_reader.FileReadError):
            file_reader.blocks(b"x", "a.zip", "application/zip")
        with self.assertRaises(file_reader.FileReadError):
            file_reader.blocks(b"", "a.pdf", "application/pdf")


class GroupTag(unittest.TestCase):
    def test_tags(self):
        with mock.patch.object(config, "BOT_PHONE", "919876543210"):
            self.assertEqual(bot._group_tag("@919876543210 WO 362 status?"), (True, "WO 362 status?"))
            self.assertEqual(bot._group_tag("@ea pending of T4?")[0], True)
            self.assertEqual(bot._group_tag("@EA pending")[1], "pending")
            self.assertFalse(bot._group_tag("email me at x@ea.com")[0])
            self.assertFalse(bot._group_tag("good morning team")[0])
            self.assertFalse(bot._group_tag("@919000000000 hi")[0])


class GroupFlow(unittest.TestCase):
    def setUp(self):
        _mem_store(self)

    def _msg(self, text, typ="text"):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        return {"waKey": "g1" + text[:3], "type": typ, "text": text, "waTimestamp": now, "receivedAt": now,
                "chat": {"kind": "group", "groupJid": "123@g.us", "name": "Sangam Site"},
                "sender": {"phone": "919800000001", "displayName": "Ritu"}}

    def test_untagged_never_reaches_answer(self):
        with mock.patch.object(bot, "_answer") as ans, mock.patch.object(config, "BOT_PHONE", "919876543210"):
            bot.handle_message(self._msg("lunch at 2?"))
            ans.assert_not_called()
            self.assertEqual(store.recent_messages(5), [])

    def test_tagged_goes_to_answer_with_group(self):
        with mock.patch.object(bot, "_answer") as ans, mock.patch.object(config, "BOT_PHONE", "919876543210"):
            bot.handle_message(self._msg("@ea WO 362 status"))
            args, kw = ans.call_args
            self.assertEqual(args[2], "919800000001")
            self.assertEqual(kw["group"]["jid"], "123@g.us")
            self.assertEqual(args[0]["text"], "WO 362 status")

    def test_group_photo_is_kept_for_its_sender(self):
        with mock.patch.object(bot, "_answer") as ans, mock.patch.object(config, "BOT_PHONE", "919876543210"):
            m = self._msg("", typ="image")
            m["media"] = {"fileName": "challan.jpg"}
            bot.handle_message(m)
            ans.assert_not_called()
            self.assertEqual(store.get("media.919800000001")["name"], "challan.jpg")

    def test_groups_off(self):
        with mock.patch.object(bot, "_answer") as ans, mock.patch.object(config, "GROUPS_ENABLED", False):
            bot.handle_message(self._msg("@ea hi"))
            ans.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class _B:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Resp:
    def __init__(self, content):
        self.content, self.stop_reason = content, "tool_use"


class EndToEnd(unittest.TestCase):
    """Mocked model: reads the PDF the asker sent in a group, then answers privately."""

    def setUp(self):
        _mem_store(self)

    def test_read_file_then_private_reply(self):
        import assistant
        import tasks
        from tests import fake
        seen = []
        replies = iter([
            _Resp([_B(type="tool_use", id="t1", name="read_last_file", input={})]),
            _Resp([_B(type="tool_use", id="t2", name="reply",
                      input={"text": "Bill total is 1,20,000.", "language": "en", "private": True})]),
        ])

        class _Msgs:
            def create(self, **kw):
                seen.append(kw)
                return next(replies)

        client = _B(beta=_B(messages=_Msgs()))
        person = {"emp_code": "AR000143", "name": "Ritu Das", "aliases": []}
        sent = []
        with fake.patch_all(fake.FakeDB()), \
                mock.patch.object(assistant, "_anthropic", lambda: client), \
                mock.patch.object(assistant.whatsapp, "download_media", lambda m: (b"%PDF-1.4", "application/pdf")), \
                mock.patch.object(tasks, "identify", lambda ph: person), \
                mock.patch.object(tasks, "scope_for", lambda p, ph: tasks.Scope(p, {"AR000143"})), \
                mock.patch.object(bot.whatsapp, "send_text", lambda to, text, key, reply_to=None, priority="normal": sent.append((to, text))), \
                mock.patch.object(bot, "_waiting_notes", lambda *a: __import__("threading").Event()):
            store.put("media.919800000001", {"msg": {"waKey": "m1"}, "at": __import__("time").time(),
                                             "name": "bill.pdf"})
            store.claim_message("gk1", "919800000001", "Ritu @ Sangam", "text")
            bot._answer({"waKey": "gk1", "text": "check this bill"}, "gk1", "919800000001", "text", True,
                        group={"jid": "123@g.us", "name": "Sangam Site"})
        # the PDF went to the model right after the tool result
        second = seen[1]["messages"][-1]["content"]
        self.assertEqual(second[0]["type"], "tool_result")
        self.assertEqual(second[1]["type"], "document")
        # no prepare_ tools offered in a group
        self.assertFalse([t for t in seen[0]["tools"] if "prepare" in t["name"]])
        # group got the short note, the asker got the answer
        self.assertEqual(sent[0][0], "123@g.us")
        self.assertIn("private chat", sent[0][1])
        self.assertEqual(sent[1][0], "919800000001")
        self.assertIn("1,20,000", sent[1][1])
