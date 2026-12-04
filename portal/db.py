"""
The portal's one way to its database: the mysql client, driven the same way
acbuild drives it (common.mysql_exec, credentials in a 0600 option file).

No connection is kept open. Every call is one client process, which costs a
few tens of milliseconds and buys the thing that matters here: the code that
talks to MySQL is the code acbuild has run for months, and there is nothing
to install. Anything that must happen in one session - an INSERT followed by
LAST_INSERT_ID(), a transaction - goes in as one script (see insert()).

Values are written with sql_str()/sql_dt()/sql_int() and never interpolated
raw. Results come back through the client's --batch format *without* --raw,
so tabs, newlines, backslashes and NUL inside a value arrive escaped and a
row can be split on tabs safely; parse_batch() undoes the escaping.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import common

SCHEMA = Path(__file__).resolve().parent / "schema.sql"
SCHEMA_VERSION = "1"


class Error(Exception):
    """A MySQL failure, message already redacted."""


# --------------------------------------------------------------------------
# value formatting
# --------------------------------------------------------------------------


def sql_str(value) -> str:
    """Quote a string the way realms.sql_quote does; None becomes NULL."""
    if value is None:
        return "NULL"
    return "'" + str(value).replace("\\", "\\\\").replace("'", "''") + "'"


def sql_int(value) -> str:
    if value is None:
        return "NULL"
    return str(int(value))


def sql_dt(value: datetime | None) -> str:
    """'YYYY-MM-DD HH:MM:SS' in UTC, or NULL."""
    if value is None:
        return "NULL"
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return "'" + value.strftime("%Y-%m-%d %H:%M:%S") + "'"


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_dt(text) -> datetime | None:
    """A DATETIME column back into an aware UTC datetime."""
    if not text:
        return None
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def iso(text) -> str:
    """Display form: the same ISO shape acbuild's now_iso() produces."""
    dt = parse_dt(text) if not isinstance(text, datetime) else text
    return dt.isoformat(timespec="seconds") if dt else ""


# --------------------------------------------------------------------------
# result parsing
# --------------------------------------------------------------------------


def _unescape(field: str):
    if field == "NULL":
        return None
    if "\\" not in field:
        return field
    out = []
    i, n = 0, len(field)
    while i < n:
        c = field[i]
        if c == "\\" and i + 1 < n:
            nxt = field[i + 1]
            out.append({"t": "\t", "n": "\n", "\\": "\\", "0": "\0"}.get(nxt, "\\" + nxt))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def parse_batch(text: str) -> list[dict]:
    """mysql --batch output (header line, then tab-separated rows) as dicts."""
    lines = [l for l in (text or "").split("\n") if l != ""]
    if not lines:
        return []
    columns = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != len(columns):
            # a second result set's header, or a warning line - skip it
            continue
        rows.append({col: _unescape(val) for col, val in zip(columns, fields)})
    return rows


# --------------------------------------------------------------------------
# running SQL
# --------------------------------------------------------------------------


def creds() -> dict:
    c = common.portal_db(common.load_raw_config(), common.load_secrets())
    if not c:
        raise Error("portal database is not configured - set auth.portal and "
                    "db_passwords.portal")
    return c


def _masks() -> list[str]:
    return common.mask_values(common.load_secrets(), common.load_raw_config())


def run(sql: str, c: dict, database: str, timeout: int = 60) -> str:
    """Run a script against `database` with `c`; raise Error on failure."""
    rc, out, err = common.mysql_exec(sql, c, database, timeout=timeout, raw=False)
    if rc:
        raise Error(common.redact(err or f"mysql exited {rc}", _masks()))
    return out


def query_with(sql: str, c: dict, database: str) -> list[dict]:
    return parse_batch(run(sql, c, database))


def query(sql: str) -> list[dict]:
    c = creds()
    return query_with(sql, c, c["database"])


def execute(sql: str) -> None:
    c = creds()
    run(sql, c, c["database"])


def insert(sql: str) -> int:
    """Run one INSERT and return its AUTO_INCREMENT id, in the same session."""
    rows = query(sql.rstrip().rstrip(";") + ";\nSELECT LAST_INSERT_ID() AS id;")
    return int(rows[0]["id"]) if rows else 0


def setting(name: str) -> str | None:
    rows = query(f"SELECT value FROM portal_setting WHERE name = {sql_str(name)}")
    return rows[0]["value"] if rows else None


def set_setting(name: str, value: str) -> None:
    execute(f"INSERT INTO portal_setting (name, value) VALUES ({sql_str(name)}, "
            f"{sql_str(value)}) ON DUPLICATE KEY UPDATE value = VALUES(value)")


def apply_schema() -> None:
    """Create every table that is missing. Safe to run on each start."""
    execute(SCHEMA.read_text())
    set_setting("schema_version", SCHEMA_VERSION)
