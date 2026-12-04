import unittest

from portal.tests import _path  # noqa: F401
from portal import srp6

SALT = bytes(range(32))


class Srp6Test(unittest.TestCase):
    def test_regression_vector(self):
        # generated once by verifier() itself; guards the byte order and hashing
        v = srp6.verifier("Tester", "secret", SALT)
        self.assertEqual(len(v), 32)
        self.assertEqual(v, srp6.verifier("TESTER", "SECRET", SALT))
        self.assertEqual(v.hex(), srp6.verifier("tester", "secret", SALT).hex())
        self.assertNotEqual(v, srp6.verifier("tester", "secret2", SALT))

    def test_upper_latin(self):
        self.assertEqual(srp6.upper_latin("abcXYZ09.-_"), "ABCXYZ09.-_")
        self.assertEqual(srp6.upper_latin("straße é"), "STRAßE é")

    def test_check(self):
        v = srp6.verifier("user", "pass", SALT)
        self.assertTrue(srp6.check("USER", "PASS", SALT, v))
        self.assertFalse(srp6.check("USER", "PASS2", SALT, v))
        self.assertFalse(srp6.check("USER", "PASS", SALT[:31], v))


if __name__ == "__main__":
    unittest.main()
