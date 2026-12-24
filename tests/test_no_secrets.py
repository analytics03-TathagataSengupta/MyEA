import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import assistant  # noqa: E402


class NoSecretsTest(unittest.TestCase):
    def test_login_secrets_hidden_personal_kept(self):
        rows = [{"Emp_Code": "AR1", "Date_of_Birth": "1990-01-01", "bank_account": "123", "Contact_number": "98",
                 "password": "x", "Login_Password": "y", "otp": "1", "reset_token": "abc", "footprint": 3,
                 "token": "BWMS-DUET-1"}, {"token": "f3Kx9qPz7Lw2Vn8Rt5Yb1Hc6Jd4Ms0Ue"}]
        out = assistant._no_secrets(rows)
        self.assertEqual(out[0]["Date_of_Birth"], "1990-01-01")
        self.assertEqual(out[0]["bank_account"], "123")
        self.assertEqual(out[0]["footprint"], 3)
        self.assertEqual(out[0]["token"], "BWMS-DUET-1")
        for k in ("password", "Login_Password", "otp", "reset_token"):
            self.assertEqual(out[0][k], "[hidden]")
        self.assertEqual(out[1]["token"], "[hidden]")


if __name__ == "__main__":
    unittest.main()
