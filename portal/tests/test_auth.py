import unittest
from datetime import datetime, timedelta, timezone

from portal.tests import _path  # noqa: F401
from portal import auth


class PasswordTest(unittest.TestCase):
    def test_round_trip(self):
        h = auth.hash_password("correct horse")
        self.assertTrue(h.startswith("scrypt$16384$8$1$"))
        self.assertTrue(auth.verify_password("correct horse", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertFalse(auth.verify_password("x", "garbage"))

    def test_rule(self):
        self.assertIsNotNone(auth.validate_portal_password("short"))
        self.assertIsNotNone(auth.validate_portal_password("x" * 129))
        self.assertIsNone(auth.validate_portal_password("x" * 8))


class TokenTest(unittest.TestCase):
    def test_stateless_csrf(self):
        now = 1_700_000_000
        t = auth.stateless_csrf(now)
        self.assertTrue(auth.check_stateless_csrf(t, now))
        self.assertTrue(auth.check_stateless_csrf(t, now + 86400))     # yesterday's still ok
        self.assertFalse(auth.check_stateless_csrf(t, now + 2 * 86400))
        self.assertFalse(auth.check_stateless_csrf(t[:-1] + "0", now))
        self.assertFalse(auth.check_stateless_csrf("", now))

    def test_token_usable(self):
        now = datetime(2026, 9, 26, 12, 0, 0, tzinfo=timezone.utc)
        row = {"used_at": None, "expires_at": "2026-09-26 13:00:00"}
        self.assertTrue(auth.token_usable(row, now))
        self.assertFalse(auth.token_usable(dict(row, used_at="2026-09-26 12:30:00"), now))
        self.assertFalse(auth.token_usable(row, now + timedelta(hours=2)))
        self.assertFalse(auth.token_usable(None, now))

    def test_cookies(self):
        self.assertEqual(auth.parse_cookies("a=1; portal_session=abc"), {"a": "1", "portal_session": "abc"})
        hdr = auth.cookie_header("tok", 14)
        self.assertIn("HttpOnly", hdr)
        self.assertIn("SameSite=Lax", hdr)
        self.assertIn("Max-Age=1209600", hdr)


class RateLimiterTest(unittest.TestCase):
    def test_limit_then_free(self):
        rl = auth.RateLimiter(3, 60)
        self.assertTrue(rl.allow("k", now=100))
        self.assertTrue(rl.allow("k", now=101))
        self.assertTrue(rl.allow("k", now=102))
        self.assertFalse(rl.allow("k", now=103))
        self.assertTrue(rl.allow("other", now=103))
        self.assertTrue(rl.allow("k", now=161))          # the first hit aged out


if __name__ == "__main__":
    unittest.main()
