import unittest

from portal.tests import _path  # noqa: F401
from portal import pages


class RenderTextTest(unittest.TestCase):
    def test_headings_paragraphs_lists_escaped(self):
        html = pages.render_text("# Title\n\nOne <b>line</b>\ntwo\n\n- a\n- b & c\n\nEnd")
        self.assertEqual(html, "<h2>Title</h2><p>One &lt;b&gt;line&lt;/b&gt; two</p>"
                               "<ul><li>a</li><li>b &amp; c</li></ul><p>End</p>")

    def test_empty(self):
        self.assertEqual(pages.render_text(""), "")


if __name__ == "__main__":
    unittest.main()


class InlineLinkTest(unittest.TestCase):
    def test_links_and_escaping(self):
        html = pages.inline('see [the page](https://x.test/a?b=1&c=2) <now>')
        self.assertEqual(html, 'see <a href="https://x.test/a?b=1&amp;c=2" rel="noopener">the page</a> &lt;now&gt;')
        self.assertEqual(pages.inline("[bad](javascript:alert(1))"), "[bad](javascript:alert(1))")
        self.assertIn('<li><a href="https://x.test/" rel="noopener">l</a></li>', pages.render_text("- [l](https://x.test/)"))


class PvpHtmlTest(unittest.TestCase):
    def test_empty_record(self):
        self.assertIn("No PvP data", pages.pvp_html(None))
        p = {"kills": 0, "today": 0, "yesterday": 0, "honor": 0, "arena_points": 0, "teams": [],
             "summary": {"played": 0}, "recent": []}
        html = pages.pvp_html(p)
        self.assertIn("Honorable kills", html)
        self.assertIn("No battleground matches recorded", html)
        self.assertNotIn("<table", html)

    def test_teams_and_matches(self):
        p = {"kills": 1234, "today": 5, "yesterday": 7, "honor": 20000, "arena_points": 300,
             "teams": [{"name": "A <b> team", "bracket": "2v2", "rating": 1650, "personal_rating": 1600,
                        "season_games": 20, "season_wins": 12, "week_games": 4, "week_wins": 3,
                        "my_season_games": 18, "my_season_wins": 11}],
             "summary": {"played": 2, "wins": 1, "losses": 1, "win_pct": 50, "killing_blows": 4,
                         "deaths": 3, "honorable_kills": 12, "damage": 1000, "healing": 20},
             "recent": [{"date": "2026-10-19 12:00:00", "name": "Warsong Gulch", "bracket": "80", "win": True,
                         "killing_blows": 3, "deaths": 1, "honorable_kills": 10, "damage": 900, "healing": 0},
                        {"date": "2026-10-18 12:00:00", "name": "Arathi Basin", "bracket": "80", "win": False,
                         "killing_blows": 1, "deaths": 2, "honorable_kills": 2, "damage": 100, "healing": 20}]}
        html = pages.pvp_html(p)
        self.assertIn("1,234", html)
        self.assertIn("A &lt;b&gt; team", html)
        self.assertIn("<td class=\"num\">12 - 8</td>", html)       # team season W - L
        self.assertIn("2 played, 1 won (50%)", html)
        self.assertIn('<td class="win">Win</td>', html)
        self.assertIn('<td class="dim">Loss</td>', html)
        self.assertNotIn("The last 2 matches", html)           # every match is shown


class ArmoryListViewTest(unittest.TestCase):
    def _data(self, view, rows):
        return {"rows": rows, "total": len(rows), "page": 1, "pages": 1, "sort": "level", "desc": True,
                "search": "", "guild_id": None, "bracket": "", "view": view}

    def _row(self, **extra):
        base = {"guid": 1, "name": "Bob", "race": 1, "class": 1, "level": 80, "online": False,
                "race_name": "Human", "class_name": "Warrior", "guild": None, "guild_id": None}
        base.update(extra)
        return base

    def test_pvp_view_columns_and_links(self):
        realms_ = [{"key": "r1", "name": "Realm"}]
        r = realms_[0]
        html = pages.armory_page(realms_, r, self._data("pvp", [self._row(kills=12, bg_played=3, bg_win_pct=None)]))
        self.assertIn("?sort=bg_wins&amp;dir=desc&amp;view=pvp", html)
        self.assertNotIn("sort=agility", html)
        self.assertIn('<td class="num">12</td>', html)
        self.assertIn('<td class="num">-</td>', html)            # no battleground yet
        self.assertIn('class="tab on" href="/armory/r1?view=pvp"', html)
        html = pages.armory_page(realms_, r, self._data("stats", [self._row(kills=0)]))
        self.assertIn("sort=agility", html)
        self.assertNotIn("sort=bg_wins", html)
        self.assertIn('class="tab on" href="/armory/r1?"', html)
