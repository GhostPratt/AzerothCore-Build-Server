import unittest
from datetime import datetime, timezone

from portal.tests import _path  # noqa: F401
from portal import db


class ParseBatchTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(db.parse_batch(""), [])

    def test_null_and_escapes(self):
        text = "id\tname\tnote\n1\tNULL\ta\\tb\\nc\\\\d\\0e\n2\tx\ty"
        rows = db.parse_batch(text)
        self.assertEqual(rows[0], {"id": "1", "name": None, "note": "a\tb\nc\\d\0e"})
        self.assertEqual(rows[1], {"id": "2", "name": "x", "note": "y"})

    def test_second_result_set_header_skipped(self):
        text = "a\tb\n1\t2\nid\n7"
        self.assertEqual(db.parse_batch(text), [{"a": "1", "b": "2"}])


class QuotingTest(unittest.TestCase):
    def test_sql_str(self):
        self.assertEqual(db.sql_str("it's"), "'it''s'")
        self.assertEqual(db.sql_str("a\\b"), "'a\\\\b'")
        self.assertEqual(db.sql_str(None), "NULL")

    def test_sql_dt(self):
        dt = datetime(2026, 9, 26, 12, 0, 5, tzinfo=timezone.utc)
        self.assertEqual(db.sql_dt(dt), "'2026-09-26 12:00:05'")
        self.assertEqual(db.sql_dt(None), "NULL")
        self.assertEqual(db.parse_dt("2026-09-26 12:00:05"), dt)
        self.assertEqual(db.iso("2026-09-26 12:00:05"), "2026-09-26T12:00:05+00:00")


if __name__ == "__main__":
    unittest.main()



class TrailingEmptyColumnTest(unittest.TestCase):
    def test_empty_last_column_kept(self):
        # mysql_exec strips only spaces and newlines, so the tab before an
        # empty last field on the final row survives and the row parses
        text = "Field\tExtra\nid\tauto_increment\ndate\t"
        self.assertEqual(db.parse_batch(text), [{"Field": "id", "Extra": "auto_increment"},
                                                {"Field": "date", "Extra": ""}])
