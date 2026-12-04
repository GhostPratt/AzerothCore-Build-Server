import unittest

from portal.tests import _path  # noqa: F401
from portal import totp


class TotpTest(unittest.TestCase):
    def test_rfc6238_vectors(self):
        # RFC 6238 appendix B, SHA-1, with the 20-byte secret "12345678901234567890"
        secret = b"12345678901234567890"
        for at, code in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
                         (1234567890, "005924"), (2000000000, "279037")):
            self.assertEqual(totp.token(secret, at), code)

    def test_verify_window(self):
        secret = b"12345678901234567890"
        self.assertTrue(totp.verify(secret, "287082", 59))
        self.assertTrue(totp.verify(secret, "287 082", 59))
        self.assertTrue(totp.verify(secret, "287082", 59 + 30))     # one step late
        self.assertTrue(totp.verify(secret, "287082", 59 - 30))     # one step early
        self.assertFalse(totp.verify(secret, "287082", 59 + 61))
        self.assertFalse(totp.verify(secret, "000000", 59))
        self.assertFalse(totp.verify(secret, "", 59))

    def test_secret_round_trip(self):
        b32 = totp.new_secret()
        self.assertEqual(len(b32), 32)
        self.assertEqual(len(totp.decode_secret(b32)), 20)
        self.assertIsNone(totp.decode_secret("not base32!"))
        self.assertIsNone(totp.decode_secret(b32[:-1]))
        self.assertEqual(totp.decode_secret(b32.lower()), totp.decode_secret(b32))

    def test_uri(self):
        uri = totp.otpauth_uri("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "PLAYER1", "My Realm")
        self.assertTrue(uri.startswith("otpauth://totp/My%20Realm%3APLAYER1?secret=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567&issuer=My+Realm"))
        self.assertIn("algorithm=SHA1&digits=6&period=30", uri)


if __name__ == "__main__":
    unittest.main()
