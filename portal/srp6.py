"""
The core's SRP6 verifier, recomputed in Python so a claim can be checked
against acore_auth.account.salt/verifier without writing anything.

From src/common/Cryptography/Authentication/SRP6.cpp:

    v = g ^ H(s || H(U ":" P)) mod N        g = 7, N = the 256-bit constant

with SHA-1 for H, and BigNumber.cpp converting byte arrays to integers
*little-endian* (BN_lebin2bn / BN_bn2lebinpad). Both salt and verifier are 32
raw bytes in the database. AccountMgr upper-cases username and password with
Utf8ToUpperOnlyLatin first (Util.cpp), which touches only ASCII a-z.
"""

from __future__ import annotations

import hashlib
import hmac

N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)
G = 7


def upper_latin(text: str) -> str:
    """Utf8ToUpperOnlyLatin: ASCII a-z go up, everything else stays."""
    return "".join(c.upper() if "a" <= c <= "z" else c for c in text)


def verifier(username: str, password: str, salt: bytes) -> bytes:
    h1 = hashlib.sha1(f"{upper_latin(username)}:{upper_latin(password)}".encode()).digest()
    x = int.from_bytes(hashlib.sha1(bytes(salt) + h1).digest(), "little")
    return pow(G, x, N).to_bytes(32, "little")


def check(username: str, password: str, salt: bytes, stored_verifier: bytes) -> bool:
    if len(salt) != 32 or len(stored_verifier) != 32:
        return False
    return hmac.compare_digest(verifier(username, password, salt), bytes(stored_verifier))
