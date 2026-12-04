"""
Time-based one-time passwords, the way the authserver checks them
(src/common/Cryptography/TOTP.cpp): HMAC-SHA1 over the 30-second step counter,
RFC 6238 truncation to six digits, and a token is accepted for the previous,
current or next step. The secret is 20 random bytes, shown to the player as
base32 - the alphabet both authenticator apps and the core's Base32::Decode
understand - and handed to the worldserver with `account set 2fa`, which
encrypts it with TOTPMasterSecret before storing it. The portal never writes
or reads the stored secret itself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse

SECRET_BYTES = 20          # Acore::Crypto::TOTP::RECOMMENDED_SECRET_LENGTH
STEP = 30
DIGITS = 6


def new_secret() -> str:
    """A fresh secret as 32 base32 characters (no padding at this length)."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode()


def decode_secret(text: str) -> bytes | None:
    """Back to bytes; None when it is not the shape new_secret() produces."""
    text = (text or "").strip().upper()
    if len(text) != 32 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in text):
        return None
    try:
        raw = base64.b32decode(text)
    except ValueError:
        return None
    return raw if len(raw) == SECRET_BYTES else None


def token(secret: bytes, at: float | None = None) -> str:
    counter = max(0, int(time.time() if at is None else at)) // STEP
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{code % 10 ** DIGITS:0{DIGITS}d}"


def verify(secret: bytes, code: str, at: float | None = None) -> bool:
    """One step of clock drift either way, like TOTP::ValidateToken."""
    code = "".join(c for c in (code or "") if c.isdigit())
    if len(code) != DIGITS:
        return False
    now = time.time() if at is None else at
    return any(hmac.compare_digest(token(secret, now + d), code) for d in (-STEP, 0, STEP))


def otpauth_uri(secret_b32: str, account: str, issuer: str) -> str:
    """What the QR code carries; the label is 'issuer:account' by convention."""
    issuer = (issuer or "AzerothCore").strip() or "AzerothCore"
    label = urllib.parse.quote(f"{issuer}:{account}", safe="")
    query = urllib.parse.urlencode({"secret": secret_b32, "issuer": issuer,
                                    "algorithm": "SHA1", "digits": DIGITS, "period": STEP})
    return f"otpauth://totp/{label}?{query}"
