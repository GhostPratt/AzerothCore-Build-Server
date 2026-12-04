import unittest

from portal.tests import _path  # noqa: F401
import realms

AUTH = {"host": "127.0.0.1", "port": 3306, "auth_db": "acore_auth",
        "pools": {"login": {"user": "login_user"}}, "portal": {"db": "acore_site", "user": "site"}}
ENTRY = {"id": "vanilla", "realm": {"world_db": "acore_world", "characters_db": "acore_characters"}}
CREDS = {"vanilla": {"login": ("login_user", "pw1"), "world": ("w", "pw2"), "characters": ("c", "pw3")}}


class RealmsPortalTest(unittest.TestCase):
    def test_create_sql_with_portal(self):
        sql = realms.create_sql(AUTH, [ENTRY], CREDS, portal=("site", "pw", "acore_site"))
        self.assertIn("CREATE DATABASE IF NOT EXISTS `acore_site`", sql)
        self.assertIn("GRANT ALL PRIVILEGES ON `acore_site` . * TO 'site'@'localhost'", sql)
        self.assertIn("CREATE USER IF NOT EXISTS 'site'@'localhost' IDENTIFIED BY 'pw'", sql)
        # only its own database
        self.assertNotIn("ON `acore_auth` . * TO 'site'", sql)

    def test_create_sql_without_portal(self):
        sql = realms.create_sql(AUTH, [ENTRY], CREDS)
        self.assertNotIn("acore_site", sql)
        self.assertNotIn("'site'", sql)

    def test_portal_grant(self):
        self.assertIsNone(realms.portal_grant(AUTH, {}))
        self.assertEqual(realms.portal_grant(AUTH, {"db_passwords": {"portal": "x"}}),
                         ("site", "x", "acore_site"))
        no_user = dict(AUTH, portal={"db": "acore_site", "user": ""})
        self.assertIsNone(realms.portal_grant(no_user, {"db_passwords": {"portal": "x"}}))

    def test_auth_settings_defaults(self):
        a = realms.auth_settings({})
        self.assertEqual(a["portal"], {"db": "acore_site", "user": ""})


if __name__ == "__main__":
    unittest.main()
