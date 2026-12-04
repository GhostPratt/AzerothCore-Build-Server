import unittest

from portal.tests import _path  # noqa: F401
from portal import paypal_api


class ConfigTest(unittest.TestCase):
    def test_hosts(self):
        self.assertEqual(paypal_api.host({"paypal_env": "live"}), "https://api-m.paypal.com")
        self.assertEqual(paypal_api.host({"paypal_env": "sandbox"}), "https://api-m.sandbox.paypal.com")
        self.assertEqual(paypal_api.host({"paypal_env": "bogus"}), "https://api-m.sandbox.paypal.com")
        self.assertTrue(paypal_api.valid_id("I-ABC_123"))
        self.assertFalse(paypal_api.valid_id("I-ABC 123"))


class TipAmountTest(unittest.TestCase):
    def test_amounts(self):
        f = paypal_api.tip_amount
        self.assertEqual(f("5"), "5.00")
        self.assertEqual(f(" $5.5 "), "5.50")
        self.assertEqual(f("500"), "500.00")
        for bad in (None, "", "0.99", "500.01", "abc", "5.555", "-5", "1e3"):
            self.assertIsNone(f(bad), bad)


if __name__ == "__main__":
    unittest.main()
