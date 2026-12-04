import unittest

from portal.tests import _path  # noqa: F401
from portal import game

PREFIXES = ["RNDBOT"]


def row(**kw):
    base = {"username": "PLAYER1", "exempt": 0, "admin_override": "none",
            "acore_account_id": 5}
    base.update(kw)
    return base


class ValidationTest(unittest.TestCase):
    def test_username(self):
        self.assertIsNone(game.validate_username("Abc.d-e_1", PREFIXES))
        self.assertIsNotNone(game.validate_username("x" * 17, PREFIXES))
        self.assertIsNotNone(game.validate_username("a b", PREFIXES))
        self.assertIsNotNone(game.validate_username("a@b", PREFIXES))
        self.assertIsNotNone(game.validate_username("", PREFIXES))
        self.assertEqual(game.validate_username("rndbot12", PREFIXES), "that name is reserved")
        self.assertIsNone(game.validate_username("rndbotx", PREFIXES))

    def test_claim_password_only_has_console_limits(self):
        self.assertIsNone(game.validate_claim_password("p"))
        self.assertIsNone(game.validate_claim_password("x" * 16))
        self.assertIsNotNone(game.validate_claim_password("x" * 17))
        self.assertIsNotNone(game.validate_claim_password(""))
        self.assertIsNotNone(game.validate_claim_password("a b"))
        self.assertIsNotNone(game.validate_claim_password("a\rb"))
        self.assertIsNotNone(game.validate_claim_password("a\nb"))

    def test_password_rules(self):
        ok = "Qz7#plmk29vx"
        self.assertIsNone(game.validate_game_password(ok, "PLAYER1", "someone@example.com"))
        self.assertIsNone(game.validate_game_password("1234567890!a"))
        self.assertIn("at least 10", game.validate_game_password("Short1!"))
        self.assertIn("at most 16", game.validate_game_password("x" * 17))
        self.assertIn("empty", game.validate_game_password(""))
        self.assertIn("spaces", game.validate_game_password("abcde fghij1!"))
        self.assertIn("digit", game.validate_game_password("abcdefghij!"))
        self.assertIn("punctuation", game.validate_game_password("abcdefghij1"))
        self.assertIn("ASCII", game.validate_game_password("abcdefghi1!\u00e9"))
        # every punctuation character counts, and only the ends are inspected
        for c in "!@#$%^&*()-_=+[]{};:'\",.<>/?\\|`~":
            self.assertIsNone(game.validate_game_password(f"qz7plmk29vx{c}"), c)

    def test_password_not_from_name_or_email(self):
        self.assertIn("account name", game.validate_game_password("Player1xyz9!", "PLAYER1", ""))
        self.assertIn("account name", game.validate_game_password("xxPLAYER1yy9!", "player1", ""))
        self.assertIn("account name", game.validate_game_password("ghost.pratt9!", "x", "ghost.pratt@example.com"))
        self.assertIn("account name", game.validate_game_password("1ghostxyz99!", "x", "ghost.pratt@example.com"))
        self.assertIn("account name", game.validate_game_password("example.com1!", "x", "ghost.pratt@example.com"))
        # a short piece of the address is not held against the password
        self.assertIsNone(game.validate_game_password("Qz7#plmk29vx", "ab", "a.b@c.d"))
        # the whole name always is, however short
        self.assertIn("account name", game.validate_game_password("Qz7#plmk29vx", "Qz7#plmk29vx", ""))

    def test_common_passwords(self):
        self.assertGreater(len(game.common_passwords()), 9000)
        self.assertTrue(game.is_common_password("password"))
        self.assertTrue(game.is_common_password("PASSWORD1!"))
        self.assertTrue(game.is_common_password("!iloveyou2024!"))
        self.assertFalse(game.is_common_password("Qz7#plmk29vx"))
        self.assertIn("common", game.validate_game_password("Password123!"))
        self.assertIn("common", game.validate_game_password("trustno1!!"))


class ClassifierTest(unittest.TestCase):
    def test_replies(self):
        self.assertEqual(game.classify("create", ["Account created: FOO"]), "ok")
        self.assertEqual(game.classify("create", ["Account with this name already exist!"]), "exists")
        self.assertEqual(game.classify("create", ["An account password can NOT be longer than 16 characters"]), "too_long")
        self.assertEqual(game.classify("setpw", ["The password was changed"]), "ok")
        self.assertEqual(game.classify("setpw", ["Account not exist: FOO"]), "not_found")
        self.assertEqual(game.classify("setpw", ["The new passwords do not match"]), "mismatch")
        self.assertEqual(game.classify("ban", ["FOO is banned permanently. Reason: x."]), "ok")
        self.assertEqual(game.classify("ban", ["Unsuccessful! A longer ban is already present on this account!"]), "longer_ban")
        self.assertEqual(game.classify("ban", ["account FOO not found"]), "not_found")
        self.assertEqual(game.classify("unban", ["FOO unbanned."]), "ok")
        self.assertEqual(game.classify("unban", ["There was an error removing the ban on FOO."]), "error")
        self.assertEqual(game.classify("unban", []), "unknown")
        self.assertEqual(game.classify("2fa_set", ["Successfully enabled two-factor authentication for 'FOO' with the specified secret."]), "ok")
        self.assertEqual(game.classify("2fa_set", ["Two-factor authentication commands are not properly setup."]), "no_master_key")
        self.assertEqual(game.classify("2fa_set", ["The provided two-factor authentication secret is not valid."]), "bad_secret")
        self.assertEqual(game.classify("2fa_off", ["Two-factor authentication has been successfully disabled."]), "ok")
        self.assertEqual(game.cmd_2fa_set("FOO", "ABC"), "account set 2fa FOO ABC")
        self.assertEqual(game.cmd_2fa_off("FOO"), "account set 2fa FOO off")
        self.assertIn("unexpected", game.message_for("unknown"))

    def test_commands(self):
        self.assertEqual(game.cmd_create("U", "p", "e@x"), "account create U p e@x")
        self.assertEqual(game.cmd_create("U", "p", ""), "account create U p")
        self.assertEqual(game.cmd_setpw("U", "p"), "account set password U p p")
        self.assertEqual(game.cmd_ban("U", game.marker_reason("https://x")),
                         "ban account U -1 Deactivated by the portal - contact https://x/contact")
        self.assertEqual(game.cmd_unban("U"), "unban account U")


class DecisionTest(unittest.TestCase):
    def test_actual_state(self):
        self.assertEqual(game.actual_state([]), "playable")
        self.assertEqual(game.actual_state([{"banreason": game.marker_reason("https://x")}]),
                         "marker_banned")
        # a ban from the time accounts needed a subscription is still the portal's own
        self.assertEqual(game.actual_state([{"banreason": "Subscription inactive - manage at x"}]),
                         "marker_banned")
        self.assertEqual(game.actual_state([{"banreason": game.marker_reason("https://x")},
                                            {"banreason": "cheating"}]), "moderation_banned")
        self.assertEqual(game.actual_state([{"banreason": None}]), "moderation_banned")

    def test_desired_state(self):
        # game accounts are free: active unless the admin deactivated them
        self.assertEqual(game.desired_state(row(), False, PREFIXES), "active")
        self.assertEqual(game.desired_state(row(admin_override="force_active"), False, PREFIXES), "active")
        self.assertEqual(game.desired_state(row(admin_override="force_inactive"), False, PREFIXES), "inactive")
        self.assertEqual(game.desired_state(row(exempt=1), False, PREFIXES), "exempt")
        self.assertEqual(game.desired_state(row(exempt=1, admin_override="force_inactive"),
                                            False, PREFIXES), "inactive")
        # GM and bot accounts are never touched, whatever the override says
        self.assertEqual(game.desired_state(row(admin_override="force_inactive"), gm=True,
                                            prefixes=PREFIXES), "exempt")
        self.assertEqual(game.desired_state(row(username="RNDBOT7", admin_override="force_inactive"),
                                            False, PREFIXES), "exempt")

    def test_decide_table(self):
        t = {("exempt", "playable"): None, ("exempt", "marker_banned"): "unban",
             ("exempt", "moderation_banned"): None,
             ("active", "playable"): None, ("active", "marker_banned"): "unban",
             ("active", "moderation_banned"): None,
             ("inactive", "playable"): "ban", ("inactive", "marker_banned"): None,
             ("inactive", "moderation_banned"): None}
        for (desired, actual), expected in t.items():
            self.assertEqual(game.decide(desired, actual), expected, (desired, actual))

    def test_display_state(self):
        self.assertEqual(game.display_state(row(), "inactive", "playable", pending=True), "pending")
        self.assertEqual(game.display_state(row(acore_account_id=None), "inactive", "playable", False), "pending")
        self.assertEqual(game.display_state(row(), "exempt", "playable", False), "exempt")
        self.assertEqual(game.display_state(row(), "active", "moderation_banned", False),
                         "blocked by moderation ban")
        self.assertEqual(game.display_state(row(), "active", "playable", False), "active")
        self.assertEqual(game.display_state(row(), "inactive", "marker_banned", False), "inactive")
        self.assertEqual(game.display_state(row(), "inactive", "playable", False), "inactive")

if __name__ == "__main__":
    unittest.main()
