"""bwms_client: filters, grouping, one-bill trail, no vendor contact details (no network)."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bwms_client as B  # noqa: E402

BILLS = [
    {"token": "BWMS-DUET-HO-26-0001", "bill_no": "INV/1", "bill_amount": 1000, "status": "InProcess",
     "payment_status": "Unpaid-Due", "vendor": {"name": "ABC Traders", "phone": "9999999999", "bank": "X"},
     "project": {"code": "DUET", "name": "Alcove Duets"}, "category": {"name": "Supply"},
     "current_step": {"name": "HO Bill Authorizer", "assigned_to": "Ashish Agarwal",
                      "assigned_to_email": "ashish.agarwal@alcoverealty.in"}, "updated_at": "2026-12-22",
     "movements": [{"step_name": "Site", "in_at": "2026-12-20", "out_at": "2026-12-21", "acted_by": "A"}]},
    {"token": "BWMS-DUET-HO-26-0002", "bill_no": "INV/2", "bill_amount": 500, "status": "AtAccounts",
     "payment_status": "Paid", "vendor": {"name": "XYZ Ltd"}, "project": {"code": "DUET", "name": "Alcove Duets"},
     "current_step": {"name": "Accounts", "assigned_to": "Dona Basu"}, "updated_at": "2026-12-21"},
]


class Bills(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(B, "_all", return_value=BILLS)
        p.start()
        self.addCleanup(p.stop)

    def test_group_by_holder(self):
        out = B.bills(group_by="holder")
        self.assertEqual(out["bills"], 2)
        self.assertEqual(out["amount"], 1500)
        self.assertEqual({g["holder"]: g["bills"] for g in out["groups"]}, {"Ashish Agarwal": 1, "Dona Basu": 1})

    def test_filters_and_single_trail(self):
        out = B.bills(holder="ashish")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["bills"][0]["trail"][0]["step"], "Site")
        self.assertEqual(B.bills(ref="xyz")["bills"][0]["token"], "BWMS-DUET-HO-26-0002")
        self.assertEqual(B.bills(payment_status="paid", ref="inv/2")["count"], 1)

    def test_vendor_name_only(self):
        b = B.bills(ref="ABC")["bills"][0]
        self.assertEqual(b["vendor"], "ABC Traders")
        self.assertNotIn("9999999999", str(b))

    def test_token_lookup(self):
        with mock.patch.object(B, "_get", return_value=BILLS[0]) as g:
            out = B.bills(ref="bwms-duet-ho-26-0001")
        g.assert_called_once_with("/bills/BWMS-DUET-HO-26-0001")
        self.assertEqual(out["bills"][0]["with"], "Ashish Agarwal")


if __name__ == "__main__":
    unittest.main()
