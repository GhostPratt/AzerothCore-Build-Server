"""
Everything the portal knows about game accounts: what a valid name and
password are, the console commands that create and ban them, how to read
the reply, how to read acore_auth, and the decision table that turns
"what the portal wants" and "what account_banned says" into a command.

Pure functions take their inputs as arguments so they can be unit tested
without a database; the three readers at the bottom are the only ones that
touch MySQL, and they only ever SELECT from acore_auth with the login pool's
account. Every write to game state is a console command run by the worker.
"""

from __future__ import annotations

import functools
import re
import string
from pathlib import Path

import common
import realms
from portal import db

# same rule as acbuild's own account form (Handler.ACCOUNT_NAME_RE): the
# console splits on spaces, and AccountMgr refuses names over 16 characters
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,16}$")
MAX_PASS = 16                      # MAX_PASS_STR in AccountMgr.h
MIN_PASS = 10                      # the portal's own rule; the core has no minimum
SPECIALS = string.punctuation      # !"#$%&'()*+,-./:;<=>?@[\]^_`{|}~
COMMON_PASSWORDS = Path(__file__).resolve().parent / "data" / "common-passwords.txt"
MIN_NAME_PART = 4                  # shorter pieces of a name or address are not checked

MARKER_PREFIX = "Deactivated by the portal"
# bans placed while game accounts needed a paid subscription; still recognised
# as the portal's own so the worker can lift them
LEGACY_MARKER_PREFIXES = ("Subscription inactive",)


def marker_reason(base_url: str) -> str:
    return f"{MARKER_PREFIX} - contact {base_url}/contact"


def is_marker(reason: str | None) -> bool:
    return (reason or "").startswith((MARKER_PREFIX,) + LEGACY_MARKER_PREFIXES)


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


def validate_username(name: str, prefixes) -> str | None:
    if not isinstance(name, str) or not USERNAME_RE.fullmatch(name):
        return ("the account name may be up to 16 letters, digits, '.', '-' or '_' "
                "- the game splits on spaces")
    if common.is_bot_name(name, prefixes):
        return "that name is reserved"
    return None


def validate_claim_password(pw: str) -> str | None:
    """A password typed to prove ownership of an existing account. It was set
    under whatever rules applied then, so only the console's own limits apply:
    it splits a command on spaces and reads it line by line."""
    if not isinstance(pw, str) or not pw:
        return "the game password may not be empty"
    if len(pw) > MAX_PASS:
        return f"the game password may be at most {MAX_PASS} characters"
    if any(c.isspace() for c in pw):
        return "the game password may not contain spaces or line breaks"
    return None


@functools.lru_cache(maxsize=1)
def common_passwords() -> frozenset:
    try:
        lines = COMMON_PASSWORDS.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return frozenset()
    return frozenset(l.strip().upper() for l in lines if l.strip() and not l.startswith("#"))


def _name_parts(username: str, email: str) -> list[str]:
    """The strings a password must not contain: the account name, the email
    address, and the pieces of its local part and domain."""
    parts = [username or ""]
    email = (email or "").strip()
    if email:
        local, _, domain = email.partition("@")
        parts += [email, local, domain] + re.split(r"[._+-]+", local) + re.split(r"[.-]+", domain)
    return [p.upper() for p in dict.fromkeys(parts) if p]


def is_common_password(pw: str) -> bool:
    """On the common list as typed, or once the digits and punctuation most
    people bolt onto a word are stripped from its ends (Password1! -> PASSWORD)."""
    upper = pw.upper()
    candidates = {upper, upper.strip(SPECIALS), upper.strip(SPECIALS + string.digits)}
    return any(c and c in common_passwords() for c in candidates)


def validate_game_password(pw: str, username: str = "", email: str = "") -> str | None:
    """The rules for a password being *set* through the portal. The core only
    enforces the 16-character ceiling (and upper-cases the password before
    hashing, so letter case can never be required)."""
    err = validate_claim_password(pw)
    if err:
        return err
    if any(not (33 <= ord(c) <= 126) for c in pw):
        # the login client sends printable ASCII; anything else cannot be typed in
        return "the game password may only use letters, digits and ASCII punctuation"
    if len(pw) < MIN_PASS:
        return f"the game password must be at least {MIN_PASS} characters"
    if not any(c.isdigit() for c in pw):
        return "the game password must contain at least one digit"
    if not any(c in SPECIALS for c in pw):
        return "the game password must contain at least one punctuation character such as ! or #"
    upper = pw.upper()
    for part in _name_parts(username, email):
        if part == upper or (len(part) >= MIN_NAME_PART and part in upper) or upper in part:
            return "the game password may not contain the account name or your email address"
    if is_common_password(pw):
        return "that password is on the list of the most common passwords - choose another"
    return None


# --------------------------------------------------------------------------
# console commands and their replies
# --------------------------------------------------------------------------


def cmd_create(user: str, pw: str, email: str) -> str:
    return f"account create {user} {pw} {email}".rstrip()


def cmd_setpw(user: str, pw: str) -> str:
    return f"account set password {user} {pw} {pw}"


def cmd_2fa_set(user: str, secret_b32: str) -> str:
    """The worldserver encrypts the secret with TOTPMasterSecret and stores it."""
    return f"account set 2fa {user} {secret_b32}"


def cmd_2fa_off(user: str) -> str:
    return f"account set 2fa {user} off"


def cmd_ban(user: str, reason: str) -> str:
    return f"ban account {user} -1 {reason}"


def cmd_unban(user: str) -> str:
    return f"unban account {user}"


# Substrings of the acore_string rows the handlers print (cs_account.cpp,
# cs_ban.cpp, acore_string ids in comments). Case-insensitive on the joined
# reply. The result feeds error messages only - success is confirmed by
# re-reading the database, because with ShowBanInWorld = 1 the ban text goes
# to the world instead of the console.
CLASSIFIERS = {
    "create": [("account created:", "ok"),                 # 1004
               ("already exist", "exists"),                # 1006
               ("longer than", "too_long")],               # 1005 / 1031
    "setpw": [("the password was changed", "ok"),          # 26
              ("account not exist", "not_found"),          # 413
              ("do not match", "mismatch"),                # 54
              ("longer than", "too_long")],                # 55
    "ban": [("is banned permanently", "ok"),               # 409
            ("longer ban is already present", "longer_ban"),   # literal in cs_ban.cpp
            ("not found", "not_found"),                    # 410
            ("account not exist", "not_found")],           # 413
    "unban": [("unbanned", "ok"),                          # 411
              ("error removing the ban", "error"),         # 412
              ("account not exist", "not_found")],         # 413
    "2fa_set": [("successfully enabled two-factor", "ok"),         # 190
                ("not properly setup", "no_master_key"),           # 88
                ("secret is not valid", "bad_secret"),             # 189
                ("secret is too long", "bad_secret"),              # 188
                ("account not exist", "not_found")],               # 413
    "2fa_off": [("successfully disabled", "ok"),                   # 95
                ("account not exist", "not_found")],               # 413
}

MESSAGES = {
    "exists": "that name is already taken",
    "too_long": "the game refused the name or password as longer than 16 characters",
    "error": "the game reported an error removing the ban",
    "not_found": "the game does not know that account",
    "mismatch": "the game reported the passwords do not match",
    "longer_ban": "a longer ban is already present on that account",
    "no_master_key": "the game server has no TOTPMasterSecret, so two-factor authentication "
                     "cannot be enabled yet",
    "bad_secret": "the game refused the two-factor secret",
    "unknown": "the game gave an unexpected reply",
}


def classify(kind: str, lines) -> str:
    joined = " ".join(lines or []).lower()
    for needle, result in CLASSIFIERS[kind]:
        if needle in joined:
            return result
    return "unknown"


def message_for(result: str) -> str:
    return MESSAGES.get(result, MESSAGES["unknown"])


# --------------------------------------------------------------------------
# decisions
# --------------------------------------------------------------------------


def actual_state(bans: list[dict]) -> str:
    """What account_banned says: playable, marker_banned or moderation_banned."""
    if not bans:
        return "playable"
    if all(is_marker(b.get("banreason")) for b in bans):
        return "marker_banned"
    return "moderation_banned"


def desired_state(row: dict, gm: bool, prefixes) -> str:
    """exempt, active or inactive - what the portal wants the account to be.

    Game accounts are free: every account is active unless the admin has
    deactivated it. GM and bot accounts are never touched; nor are rows
    flagged exempt, unless the admin deactivates them explicitly.
    """
    if gm or common.is_bot_name(row.get("username", ""), prefixes):
        return "exempt"
    if (row.get("admin_override") or "none") == "force_inactive":
        return "inactive"
    if int(row.get("exempt") or 0):
        return "exempt"
    return "active"


def decide(desired: str, actual: str) -> str | None:
    """Which command, if any, moves `actual` towards `desired`.

    A moderation ban is never touched: unbanning would lift it, and banning
    on top would make BanMgr deactivate it (BanMgr.cpp: it sets the existing
    row inactive and inserts ours). Such rows are re-checked next reconcile.
    """
    if actual == "moderation_banned":
        return None
    if desired in ("exempt", "active"):
        return "unban" if actual == "marker_banned" else None
    return "ban" if actual == "playable" else None


def display_state(row: dict, desired: str, actual: str, pending: bool) -> str:
    """The one word the player and the admin see."""
    if pending or not row.get("acore_account_id"):
        return "pending"
    if desired == "exempt":
        return "exempt"
    if actual == "moderation_banned" and desired == "active":
        return "blocked by moderation ban"
    if desired == "active" and actual == "playable":
        return "active"
    return "inactive"


# --------------------------------------------------------------------------
# acore_auth readers (SELECT only, login-pool credentials)
# --------------------------------------------------------------------------


def auth_creds() -> tuple[dict, str]:
    raw = common.load_raw_config()
    sec = common.load_secrets()
    auth = realms.auth_settings(raw)
    c = common.mysql_creds(auth, sec)
    if not c:
        raise db.Error("no login-database credentials stored (db_passwords.login)")
    return c, auth["auth_db"]


def _auth_query(sql: str) -> list[dict]:
    c, database = auth_creds()
    return db.query_with(sql, c, database)


def lookup_account(username: str) -> dict | None:
    if not USERNAME_RE.fullmatch(username or ""):
        return None
    rows = _auth_query(f"SELECT id, username FROM account "
                       f"WHERE username = UPPER({db.sql_str(username)})")
    return {"id": int(rows[0]["id"]), "username": rows[0]["username"]} if rows else None


def account_srp(username: str) -> dict | None:
    """id, salt and verifier as bytes - what srp6.check needs."""
    if not USERNAME_RE.fullmatch(username or ""):
        return None
    rows = _auth_query(f"SELECT id, username, HEX(salt) AS salt, HEX(verifier) AS verifier "
                       f"FROM account WHERE username = UPPER({db.sql_str(username)})")
    if not rows:
        return None
    r = rows[0]
    try:
        return {"id": int(r["id"]), "username": r["username"],
                "salt": bytes.fromhex(r["salt"] or ""),
                "verifier": bytes.fromhex(r["verifier"] or "")}
    except ValueError:
        return None


def effective_bans(acore_id: int) -> list[dict]:
    """The rows the authserver would honour (LoginDatabase.cpp: active = 1 and
    either not yet expired or permanent, where permanent is unbandate = bandate)."""
    return _auth_query(
        f"SELECT bandate, unbandate, banreason FROM account_banned "
        f"WHERE id = {int(acore_id)} AND active = 1 "
        f"AND (unbandate > UNIX_TIMESTAMP() OR unbandate = bandate)")


def has_2fa(acore_id: int) -> bool:
    rows = _auth_query(f"SELECT totp_secret IS NOT NULL AS on_ FROM account WHERE id = {int(acore_id)}")
    return bool(rows) and rows[0]["on_"] == "1"


def totp_ids(acore_ids) -> set:
    """Which of these accounts have two-factor authentication on, in one query."""
    ids = sorted({int(i) for i in acore_ids if i})
    if not ids:
        return set()
    rows = _auth_query(f"SELECT id FROM account WHERE totp_secret IS NOT NULL "
                       f"AND id IN ({', '.join(map(str, ids))})")
    return {int(r["id"]) for r in rows}


def is_gm(acore_id: int) -> bool:
    return bool(_auth_query(f"SELECT 1 AS x FROM account_access WHERE id = {int(acore_id)} LIMIT 1"))


def gm_ids() -> set:
    """Every account with any access level, in one query (for the admin view)."""
    return {int(r["id"]) for r in _auth_query("SELECT DISTINCT id FROM account_access")}


def all_accounts() -> list[tuple[int, str]]:
    rows = _auth_query("SELECT id, username FROM account ORDER BY id")
    return [(int(r["id"]), r["username"]) for r in rows]
