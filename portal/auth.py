"""
Portal authentication primitives: password hashing, sessions, CSRF, one-time
email tokens and an in-process rate limiter.

The portal password is a website password and never reaches the worldserver
console, so it is hashed with scrypt and may be anything 8-128 characters
long. Sessions and one-time tokens are stored hashed (SHA-256) so a database
read-out does not hand out live cookies or reset links.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from datetime import timedelta

from portal import db

PASSWORD_MIN, PASSWORD_MAX = 8, 128
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1

# A random key per process: only needed to make the sign-in/sign-up forms
# unforgeable by a cross-site POST. It does not have to survive a restart -
# the worst case is one form that has to be reloaded.
INSTANCE_KEY = secrets.token_bytes(32)

TOKEN_LIFETIME = {"verify": timedelta(hours=24), "reset": timedelta(hours=1)}
COOKIE = "portal_session"


# --------------------------------------------------------------------------
# passwords
# --------------------------------------------------------------------------


def validate_portal_password(pw: str) -> str | None:
    if not isinstance(pw, str) or len(pw) < PASSWORD_MIN:
        return f"the password must be at least {PASSWORD_MIN} characters"
    if len(pw) > PASSWORD_MAX:
        return f"the password may be at most {PASSWORD_MAX} characters"
    return None


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                            dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, digest_hex = stored.split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex), n=int(n),
                                r=int(r), p=int(p), dklen=len(bytes.fromhex(digest_hex)))
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(digest, bytes.fromhex(digest_hex))


# verified against when the email is unknown, so a failed sign-in costs the
# same time either way and does not say whether the address exists
DUMMY_HASH = hash_password("not-a-real-password")


# --------------------------------------------------------------------------
# tokens and CSRF
# --------------------------------------------------------------------------


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _day_bucket(now: float | None = None) -> int:
    return int((now if now is not None else time.time()) // 86400)


def stateless_csrf(now: float | None = None) -> str:
    """For forms shown before a session exists (sign in, sign up, forgot)."""
    bucket = _day_bucket(now)
    return f"{bucket}." + hmac.new(INSTANCE_KEY, str(bucket).encode(), "sha256").hexdigest()


def check_stateless_csrf(token: str, now: float | None = None) -> bool:
    """Accept today's and yesterday's bucket, so a form open over midnight works."""
    if not token or "." not in token:
        return False
    bucket_text, _, mac = token.partition(".")
    if not bucket_text.isdigit():
        return False
    bucket = int(bucket_text)
    if bucket not in (_day_bucket(now), _day_bucket(now) - 1):
        return False
    expected = hmac.new(INSTANCE_KEY, str(bucket).encode(), "sha256").hexdigest()
    return hmac.compare_digest(mac, expected)


def token_usable(row: dict, now) -> bool:
    """Pure part of consume_token: unused and not past expires_at."""
    if not row or row.get("used_at"):
        return False
    expires = db.parse_dt(row.get("expires_at"))
    return bool(expires and expires > now)


def issue_token(portal_account_id: int, kind: str) -> str:
    """A new one-time token; older unused tokens of that kind are expired."""
    if kind not in TOKEN_LIFETIME:
        raise ValueError(kind)
    raw = secrets.token_urlsafe(32)
    now = db.utcnow()
    db.execute(
        f"UPDATE portal_token SET expires_at = {db.sql_dt(now)} "
        f"WHERE portal_account_id = {int(portal_account_id)} AND kind = {db.sql_str(kind)} "
        f"AND used_at IS NULL AND expires_at > {db.sql_dt(now)};\n"
        f"INSERT INTO portal_token (portal_account_id, kind, token_hash, expires_at, created_at) "
        f"VALUES ({int(portal_account_id)}, {db.sql_str(kind)}, {db.sql_str(token_hash(raw))}, "
        f"{db.sql_dt(now + TOKEN_LIFETIME[kind])}, {db.sql_dt(now)});")
    return raw


def consume_token(raw: str, kind: str) -> int | None:
    """The account id the token belongs to, marking it used; None when invalid."""
    if not raw or len(raw) > 128:
        return None
    now = db.utcnow()
    rows = db.query(
        f"SELECT id, portal_account_id, expires_at, used_at FROM portal_token "
        f"WHERE token_hash = {db.sql_str(token_hash(raw))} AND kind = {db.sql_str(kind)}")
    row = rows[0] if rows else None
    if not token_usable(row, now):
        return None
    db.execute(f"UPDATE portal_token SET used_at = {db.sql_dt(now)} WHERE id = {int(row['id'])}")
    return int(row["portal_account_id"])


# --------------------------------------------------------------------------
# sessions
# --------------------------------------------------------------------------


def parse_cookies(header: str | None) -> dict:
    out = {}
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k:
            out[k] = v
    return out


def cookie_header(raw_token: str, days: int) -> str:
    return (f"{COOKIE}={raw_token}; Path=/; HttpOnly; Secure; SameSite=Lax; "
            f"Max-Age={int(days) * 86400}")


def clear_cookie_header() -> str:
    return f"{COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"


def new_session(portal_account_id: int, ip: str, days: int) -> tuple[str, str]:
    """Insert a session; returns (raw cookie token, csrf token)."""
    raw = secrets.token_urlsafe(32)
    csrf = secrets.token_hex(16)
    now = db.utcnow()
    db.execute(
        f"INSERT INTO portal_session (token_hash, portal_account_id, csrf_token, ip, "
        f"created_at, expires_at) VALUES ({db.sql_str(token_hash(raw))}, "
        f"{int(portal_account_id)}, {db.sql_str(csrf)}, {db.sql_str(ip[:45])}, "
        f"{db.sql_dt(now)}, {db.sql_dt(now + timedelta(days=int(days)))});\n"
        f"UPDATE portal_account SET last_login_at = {db.sql_dt(now)} "
        f"WHERE id = {int(portal_account_id)};")
    return raw, csrf


def load_session(cookie_hdr: str | None) -> dict | None:
    """The session row joined with its account, or None. Expired rows go."""
    raw = parse_cookies(cookie_hdr).get(COOKIE, "")
    if not raw or len(raw) > 128:
        return None
    th = token_hash(raw)
    now = db.utcnow()
    rows = db.query(
        f"SELECT s.token_hash, s.portal_account_id, s.csrf_token, s.expires_at, "
        f"a.email, a.email_verified_at, a.password_hash "
        f"FROM portal_session s JOIN portal_account a ON a.id = s.portal_account_id "
        f"WHERE s.token_hash = {db.sql_str(th)}")
    if not rows:
        return None
    row = rows[0]
    expires = db.parse_dt(row["expires_at"])
    if not expires or expires <= now:
        db.execute(f"DELETE FROM portal_session WHERE token_hash = {db.sql_str(th)}")
        return None
    row["raw_token"] = raw
    row["portal_account_id"] = int(row["portal_account_id"])
    return row


def end_session(raw_token: str) -> None:
    if raw_token:
        db.execute(f"DELETE FROM portal_session WHERE token_hash = "
                   f"{db.sql_str(token_hash(raw_token))}")


def end_other_sessions(portal_account_id: int, keep_hash: str | None = None) -> None:
    keep = f" AND token_hash <> {db.sql_str(keep_hash)}" if keep_hash else ""
    db.execute(f"DELETE FROM portal_session WHERE portal_account_id = "
               f"{int(portal_account_id)}{keep}")


def housekeeping() -> None:
    """Drop expired sessions and tokens; the worker calls this now and then."""
    now = db.sql_dt(db.utcnow())
    db.execute(f"DELETE FROM portal_session WHERE expires_at <= {now};\n"
               f"DELETE FROM portal_token WHERE expires_at <= {now} OR used_at IS NOT NULL;")


# --------------------------------------------------------------------------
# rate limiting
# --------------------------------------------------------------------------


class RateLimiter:
    """Sliding window per key, in memory. A restart forgets everything, which
    is fine: the limits exist to slow a guesser down, not to keep books."""

    def __init__(self, limit: int, window_seconds: float):
        self.limit = int(limit)
        self.window = float(window_seconds)
        self._hits: dict = {}
        self._lock = threading.Lock()

    def allow(self, key, now: float | None = None) -> bool:
        """Record one attempt for `key`; False when it is over the limit."""
        now = time.time() if now is None else now
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self._hits) > 10000:      # keep memory bounded under a flood
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= now - self.window]:
                    self._hits.pop(k, None)
            return True


LIMITS = {
    "login_ip": RateLimiter(10, 600),
    "login_email": RateLimiter(5, 600),
    "signup_ip": RateLimiter(5, 3600),
    "forgot_email": RateLimiter(3, 3600),
    "forgot_ip": RateLimiter(10, 3600),
    "claim_account": RateLimiter(10, 3600),
    "claim_ip": RateLimiter(10, 3600),
    "token_ip": RateLimiter(20, 3600),
    "contact_ip": RateLimiter(5, 3600),
    "tip_ip": RateLimiter(10, 3600),
    "2fa_code": RateLimiter(10, 600),        # per game account: six digits are guessable
    "2fa_off": RateLimiter(5, 3600),         # per portal account: a password prompt
}


def allow(name: str, key) -> bool:
    return LIMITS[name].allow(key)
