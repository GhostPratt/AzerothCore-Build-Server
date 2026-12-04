"""
The portal's queries against its own tables, in one place, so the HTTP
handlers, the worker and acbuild's admin endpoints all read and write the
same rows the same way. Nothing here touches acore_auth (see game.py) or
issues console commands (see worker.py).
"""

from __future__ import annotations

from portal import db

EMAIL_MAX = 254

GAME_COLUMNS = ("id, username, acore_account_id, portal_account_id, source, exempt, "
                "admin_override, enforcement_state, enforcement_checked_at, last_error, "
                "created_at, updated_at")


def _int(value):
    return int(value) if value not in (None, "") else None


def _game_row(r: dict) -> dict:
    r["id"] = int(r["id"])
    r["acore_account_id"] = _int(r.get("acore_account_id"))
    r["portal_account_id"] = _int(r.get("portal_account_id"))
    r["exempt"] = int(r.get("exempt") or 0)
    return r


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------


def enforcement_enabled() -> bool:
    return db.setting("enforcement_enabled") == "1"


def request_reconcile() -> None:
    db.set_setting("reconcile_requested_at", db.sql_dt(db.utcnow()).strip("'"))


# --------------------------------------------------------------------------
# portal accounts
# --------------------------------------------------------------------------


def portal_account_by_email(email: str) -> dict | None:
    rows = db.query(f"SELECT id, email, password_hash, email_verified_at "
                    f"FROM portal_account WHERE email = {db.sql_str(email.lower())}")
    if not rows:
        return None
    rows[0]["id"] = int(rows[0]["id"])
    return rows[0]


def portal_account_by_id(portal_account_id: int) -> dict | None:
    rows = db.query(f"SELECT id, email, password_hash, email_verified_at "
                    f"FROM portal_account WHERE id = {int(portal_account_id)}")
    if not rows:
        return None
    rows[0]["id"] = int(rows[0]["id"])
    return rows[0]


def create_portal_account(email: str, password_hash: str) -> int:
    now = db.sql_dt(db.utcnow())
    return db.insert(f"INSERT INTO portal_account (email, password_hash, created_at) "
                     f"VALUES ({db.sql_str(email.lower())}, {db.sql_str(password_hash)}, {now})")


def set_portal_password(portal_account_id: int, password_hash: str) -> None:
    db.execute(f"UPDATE portal_account SET password_hash = {db.sql_str(password_hash)} "
               f"WHERE id = {int(portal_account_id)}")


def mark_verified(portal_account_id: int) -> None:
    db.execute(f"UPDATE portal_account SET email_verified_at = COALESCE(email_verified_at, "
               f"{db.sql_dt(db.utcnow())}) WHERE id = {int(portal_account_id)}")





# --------------------------------------------------------------------------
# game accounts
# --------------------------------------------------------------------------


def game_account(game_account_id: int) -> dict | None:
    rows = db.query(f"SELECT {GAME_COLUMNS} FROM game_account WHERE id = {int(game_account_id)}")
    return _game_row(rows[0]) if rows else None


def game_account_by_username(username: str) -> dict | None:
    rows = db.query(f"SELECT {GAME_COLUMNS} FROM game_account "
                    f"WHERE username = UPPER({db.sql_str(username)})")
    return _game_row(rows[0]) if rows else None


def game_accounts_for(portal_account_id: int) -> list[dict]:
    rows = db.query(f"SELECT {GAME_COLUMNS} FROM game_account "
                    f"WHERE portal_account_id = {int(portal_account_id)} ORDER BY id")
    return [_game_row(r) for r in rows]


def enforced_game_accounts() -> list[dict]:
    rows = db.query(f"SELECT {GAME_COLUMNS} FROM game_account "
                    f"WHERE acore_account_id IS NOT NULL ORDER BY id")
    return [_game_row(r) for r in rows]


def insert_game_account(username: str, portal_account_id: int | None, source: str,
                        exempt: int, acore_account_id: int | None = None) -> int:
    now = db.sql_dt(db.utcnow())
    return db.insert(
        f"INSERT INTO game_account (username, acore_account_id, portal_account_id, source, "
        f"exempt, created_at, updated_at) VALUES (UPPER({db.sql_str(username)}), "
        f"{db.sql_int(acore_account_id)}, {db.sql_int(portal_account_id)}, "
        f"{db.sql_str(source)}, {int(exempt)}, {now}, {now})")


def requested_count(portal_account_id: int) -> int:
    """Game accounts this portal account created here (claimed ones do not count)."""
    rows = db.query(f"SELECT COUNT(*) AS n FROM game_account WHERE portal_account_id = "
                    f"{int(portal_account_id)} AND source = 'portal'")
    return int(rows[0]["n"]) if rows else 0


def update_game_account(game_account_id: int, **fields) -> None:
    """fields are already-formatted SQL values (use db.sql_str / sql_dt / sql_int)."""
    sets = [f"{k} = {v}" for k, v in fields.items()]
    sets.append(f"updated_at = {db.sql_dt(db.utcnow())}")
    db.execute(f"UPDATE game_account SET {', '.join(sets)} WHERE id = {int(game_account_id)}")


# --------------------------------------------------------------------------
# console actions
# --------------------------------------------------------------------------


def enqueue(kind: str, requested_by: str, game_account_id: int | None = None,
            portal_account_id: int | None = None, secret: str | None = None,
            email: str | None = None) -> int:
    now = db.sql_dt(db.utcnow())
    return db.insert(
        f"INSERT INTO console_action (game_account_id, portal_account_id, kind, secret, email, "
        f"status, requested_by, created_at, updated_at) VALUES ("
        f"{db.sql_int(game_account_id)}, {db.sql_int(portal_account_id)}, {db.sql_str(kind)}, "
        f"{db.sql_str(secret)}, {db.sql_str(email)}, 'pending', {db.sql_str(requested_by)}, "
        f"{now}, {now})")


def action(action_id: int) -> dict | None:
    rows = db.query(f"SELECT id, game_account_id, portal_account_id, kind, status, attempts, "
                    f"last_error, console_reply, created_at, finished_at FROM console_action "
                    f"WHERE id = {int(action_id)}")
    return rows[0] if rows else None


def pending_actions(limit: int = 50) -> list[dict]:
    return db.query(f"SELECT id, game_account_id, portal_account_id, kind, secret, email, "
                    f"status, attempts, requested_by, created_at FROM console_action "
                    f"WHERE status IN ('pending', 'running') ORDER BY id LIMIT {int(limit)}")


def pending_game_account_ids() -> set:
    rows = db.query("SELECT DISTINCT game_account_id FROM console_action "
                    "WHERE status IN ('pending', 'running') AND game_account_id IS NOT NULL")
    return {int(r["game_account_id"]) for r in rows}


def update_action(action_id: int, **fields) -> None:
    sets = [f"{k} = {v}" for k, v in fields.items()]
    sets.append(f"updated_at = {db.sql_dt(db.utcnow())}")
    db.execute(f"UPDATE console_action SET {', '.join(sets)} WHERE id = {int(action_id)}")


def finish_action(action_id: int, status: str, error: str | None = None,
                  reply: str | None = None) -> None:
    """done/failed/expired: the secret is dropped the moment a row settles."""
    now = db.sql_dt(db.utcnow())
    db.execute(
        f"UPDATE console_action SET status = {db.sql_str(status)}, secret = NULL, "
        f"last_error = {db.sql_str(error)}, console_reply = {db.sql_str(reply)}, "
        f"finished_at = {now}, updated_at = {now} WHERE id = {int(action_id)}")


def action_counts() -> dict:
    rows = db.query("SELECT status, COUNT(*) AS n FROM console_action GROUP BY status")
    return {r["status"]: int(r["n"]) for r in rows}


def recent_actions(limit: int = 50) -> list[dict]:
    return db.query(f"SELECT a.id, a.game_account_id, g.username, a.portal_account_id, a.kind, "
                    f"a.status, a.attempts, a.requested_by, a.last_error, a.console_reply, "
                    f"a.created_at, a.finished_at, (a.secret IS NOT NULL) AS has_secret "
                    f"FROM console_action a LEFT JOIN game_account g ON g.id = a.game_account_id "
                    f"ORDER BY a.id DESC LIMIT {int(limit)}")


# --------------------------------------------------------------------------
# tips
# --------------------------------------------------------------------------


def insert_tip(amount: str, portal_account_id: int | None, message: str | None) -> int:
    return db.insert(f"INSERT INTO tip (portal_account_id, amount, status, message, created_at) "
                     f"VALUES ({db.sql_int(portal_account_id)}, {db.sql_str(amount)}, 'created', "
                     f"{db.sql_str(message)}, {db.sql_dt(db.utcnow())})")


def set_tip_order(tip_id: int, order_id: str) -> None:
    db.execute(f"UPDATE tip SET order_id = {db.sql_str(order_id)} WHERE id = {int(tip_id)}")


def tip_by_order(order_id: str) -> dict | None:
    rows = db.query(f"SELECT id, order_id, portal_account_id, amount, status FROM tip "
                    f"WHERE order_id = {db.sql_str(order_id)}")
    return rows[0] if rows else None


def finish_tip(tip_id: int, status: str, capture_id: str | None = None,
               payer_email: str | None = None, amount: str | None = None) -> None:
    sets = [f"status = {db.sql_str(status)}", f"capture_id = {db.sql_str(capture_id)}",
            f"payer_email = {db.sql_str(payer_email)}"]
    if amount:
        sets.append(f"amount = {db.sql_str(amount)}")
    if status == "captured":
        sets.append(f"captured_at = {db.sql_dt(db.utcnow())}")
    db.execute(f"UPDATE tip SET {', '.join(sets)} WHERE id = {int(tip_id)}")


def recent_tips(limit: int = 30) -> list[dict]:
    return db.query(f"SELECT t.id, t.amount, t.currency, t.status, t.payer_email, t.message, "
                    f"t.created_at, t.captured_at, a.email FROM tip t "
                    f"LEFT JOIN portal_account a ON a.id = t.portal_account_id "
                    f"ORDER BY t.id DESC LIMIT {int(limit)}")


def tip_totals() -> dict:
    rows = db.query("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM tip "
                    "WHERE status = 'captured'")
    return {"count": int(rows[0]["n"]), "total": rows[0]["total"]} if rows else {"count": 0, "total": "0"}
