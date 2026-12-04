import unittest

from portal.tests import _path  # noqa: F401
from portal import armory


class EquipmentTest(unittest.TestCase):
    def test_parse_equipment(self):
        pairs = armory.parse_equipment("0 0 0 0 0 0 20901 0 23375 0 20996 0 1366 0 1367 0 21000 0 20993 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0")
        self.assertEqual(len(pairs), 19)
        self.assertEqual(pairs[3], (20901, 0))        # shirt
        self.assertEqual(pairs[0], (0, 0))
        self.assertEqual(armory.parse_equipment("")[0], (0, 0))
        self.assertEqual(armory.parse_equipment("x y")[0], (0, 0))

    def test_viewer_slot(self):
        vs = armory.viewer_slot
        self.assertEqual(vs(0, 1), 1)              # head
        self.assertEqual(vs(4, 5), 5)              # chest
        self.assertEqual(vs(4, 20), 20)            # robe
        self.assertEqual(vs(15, 13), 21)           # one-hand in main hand
        self.assertEqual(vs(15, 17), 17)           # two-hander
        self.assertEqual(vs(16, 13), 22)           # one-hand in off hand
        self.assertEqual(vs(16, 14), 14)           # shield
        self.assertEqual(vs(16, 23), 23)           # held in off hand
        self.assertEqual(vs(17, 15), 15)           # bow
        self.assertEqual(vs(17, 26), 26)           # wand / gun
        self.assertIsNone(vs(17, 28))              # relic
        for hidden in (1, 10, 11, 12, 13):          # neck, rings, trinkets
            self.assertIsNone(vs(hidden, 11))

    def test_sortable_whitelist(self):
        self.assertIn("agility", armory.SORTABLE)
        self.assertNotIn("account", armory.SORTABLE)
        self.assertTrue(all(col in armory.SORTABLE for col, _ in armory.STAT_COLUMNS))


if __name__ == "__main__":
    unittest.main()


class CacheTest(unittest.TestCase):
    def test_invalidate_by_tuple_prefix(self):
        armory._cache.clear()
        armory.cached(("list", "r1", "level"), 60, lambda: 1)
        armory.cached(("list", "r2", "level"), 60, lambda: 2)
        armory.cached(("char", "r1", "bob"), 60, lambda: 3)
        armory.invalidate("list", "r1")
        self.assertNotIn(("list", "r1", "level"), armory._cache)
        self.assertIn(("list", "r2", "level"), armory._cache)
        self.assertIn(("char", "r1", "bob"), armory._cache)


class EnchantTest(unittest.TestCase):
    def test_parse_enchantments(self):
        text = "3847 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 2803 0 0 2803 0 0 0 0 0 0 0 0 0 0 0 "
        self.assertEqual(armory.parse_enchantments(text), [3847, 2803])
        self.assertEqual(armory.parse_enchantments(""), [])
        self.assertEqual(armory.parse_enchantments("x 0 0"), [])


class SuffixTest(unittest.TestCase):
    def test_suffix_values(self):
        armory._rows.clear()
        armory._rows["ItemRandomSuffix"] = {16: tuple([16] + [0] * 18 + [2803, 2804, 0, 0, 0] + [5000, 2500, 0, 0, 0])}
        armory._rows["RandPropPoints"] = {200: (200, 170, 126, 95, 73, 53, 148, 110, 82, 63, 46, 128, 95, 71, 55, 40)}
        self.assertEqual(armory.suffix_values(-16, 200, 4, 1), {2803: 85, 2804: 42})    # epic head: 170
        self.assertEqual(armory.suffix_values(-16, 200, 3, 10), {2803: 55, 2804: 27})   # rare hands: 110
        self.assertEqual(armory.suffix_values(16, 200, 4, 1), {})
        armory._rows.clear()


class FilterTest(unittest.TestCase):
    def test_brackets(self):
        self.assertEqual(armory.bracket_bounds("10-19"), (10, 19))
        self.assertEqual(armory.bracket_bounds("70-80"), (70, 80))
        self.assertIsNone(armory.bracket_bounds("1-9"))
        self.assertIsNone(armory.bracket_bounds("10-19; DROP"))


class PvpTest(unittest.TestCase):
    def test_bracket_label(self):
        self.assertEqual(armory.bracket_label(1), "10-19")
        self.assertEqual(armory.bracket_label("7"), "70-79")
        self.assertEqual(armory.bracket_label(8), "80")
        self.assertEqual(armory.bracket_label(0), "?")
        self.assertEqual(armory.bracket_label(None), "?")

    def test_kills_sortable_and_bg_names(self):
        self.assertEqual(armory.SORTABLE["kills"], "c.totalKills")
        self.assertTrue(all(col in armory.SORTABLE for col, _ in armory.PVP_COLUMNS))
        self.assertIn("bg_wins", armory.PVP_JOINED)
        self.assertNotIn("kills", armory.PVP_JOINED)
        self.assertEqual(armory.BG_TYPES[2], "Warsong Gulch")
        self.assertEqual(armory.ARENA_TYPES[3], "3v3")

    def test_pvp_summary(self):
        self.assertEqual(armory.pvp_summary([])["played"], 0)
        self.assertEqual(armory.pvp_summary([])["win_pct"], 0)
        ms = [{"win": True, "killing_blows": 3, "deaths": 1, "honorable_kills": 10, "damage": 500, "healing": 0},
              {"win": False, "killing_blows": 0, "deaths": 4, "honorable_kills": 2, "damage": 100, "healing": 50},
              {"win": True, "killing_blows": 1, "deaths": 0, "honorable_kills": 5, "damage": None, "healing": 20}]
        sm = armory.pvp_summary(ms)
        self.assertEqual((sm["played"], sm["wins"], sm["losses"], sm["win_pct"]), (3, 2, 1, 67))
        self.assertEqual((sm["killing_blows"], sm["deaths"], sm["honorable_kills"]), (4, 5, 17))
        self.assertEqual((sm["damage"], sm["healing"]), (600, 70))
