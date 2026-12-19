import unittest
from unittest import mock

import actions
import features
import tasks
from features import unknown_ticket as ut
from tests.fake import FakeDB, new_state, patch_all, scope

PHONE = "919999999999"


class UnknownTicketTests(unittest.TestCase):
    def test_drafts_a_ticket_to_the_owner_raised_by_the_asker(self):
        got = {}

        def fake(sc, ph, solver, task_name, due):
            got.update(asker=sc.me["emp_code"], solver=solver, task=task_name, due=due)
            return {"status": "awaiting_confirmation"}
        with patch_all(FakeDB({})), mock.patch.object(actions, "prepare_ticket", fake):
            out = ut.run(scope("AR000143"), PHONE, "prepare_unknown_ticket",
                         {"summary": "Vendor ledger for Sangam", "question": "sangam vendor ledger dao",
                          "reason": "no tool for ledgers"}, new_state())
        self.assertEqual(out["status"], "awaiting_confirmation")
        self.assertEqual((got["asker"], got["solver"]), ("AR000143", "AR002251"))
        self.assertTrue(got["task"].startswith("[WhatsApp bot] Vendor ledger for Sangam"))
        self.assertIn("Asked: sangam vendor ledger dao", got["task"])
        self.assertTrue(got["due"].endswith("18:00"))

    def test_not_offered_to_the_owner_and_can_be_turned_off(self):
        with patch_all(FakeDB({})):
            self.assertIn("prepare_unknown_ticket", [t["name"] for t in features.tools_for(scope("AR000143"))])
            self.assertNotIn("prepare_unknown_ticket", [t["name"] for t in features.tools_for(scope("AR002251"))])
            with mock.patch.dict("os.environ", {"UNKNOWN_TICKET": "0"}):
                self.assertNotIn("prepare_unknown_ticket",
                                 [t["name"] for t in features.tools_for(scope("AR000143"))])
                with self.assertRaises(tasks.ScopeError):
                    ut.run(scope("AR000143"), PHONE, "prepare_unknown_ticket", {"summary": "x y z"}, new_state())
            with self.assertRaises(tasks.ScopeError):
                ut.run(scope("AR000143"), PHONE, "prepare_unknown_ticket", {"summary": " "}, new_state())


if __name__ == "__main__":
    unittest.main()
