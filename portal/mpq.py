"""
A reader for the MPQ archives a 3.3.5a client ships, in the standard library.

Covers what those archives use: format 1 and 2 headers (the hi-word offset
table of v2), hash and block tables encrypted with the well-known keys,
sector-compressed and single-unit files, file encryption with the FIX_KEY
adjustment, and the three compressions found in WotLK game data: zlib,
bzip2 and PKWARE DCL "implode". Huffman and ADPCM only occur in audio, which
the armory never reads, so they raise.

A Client stacks the archives in the client's load order and resolves a path
from the last archive that has it, which is how patches override base data.

References: the format description in StormLib (Ladislav Zezula) and Mark
Adler's blast.c for the DCL decoder; nothing here is copied from either.
"""

from __future__ import annotations

import bz2
import struct
import threading
import zlib
from pathlib import Path

MPQ_HASH_TABLE_INDEX, MPQ_HASH_NAME_A, MPQ_HASH_NAME_B, MPQ_HASH_FILE_KEY = 0, 1, 2, 3
FLAG_IMPLODE, FLAG_COMPRESS, FLAG_ENCRYPTED, FLAG_FIX_KEY = 0x100, 0x200, 0x10000, 0x20000
FLAG_PATCH, FLAG_SINGLE_UNIT, FLAG_DELETED, FLAG_SECTOR_CRC, FLAG_EXISTS = \
    0x100000, 0x1000000, 0x2000000, 0x4000000, 0x80000000
HASH_EMPTY, HASH_DELETED = 0xFFFFFFFF, 0xFFFFFFFE


class MPQError(Exception):
    pass


# --------------------------------------------------------------------------
# hashing and encryption
# --------------------------------------------------------------------------

def _crypt_table() -> list[int]:
    table = [0] * 0x500
    seed = 0x00100001
    for i in range(0x100):
        idx = i
        for _ in range(5):
            seed = (seed * 125 + 3) % 0x2AAAAB
            t1 = (seed & 0xFFFF) << 16
            seed = (seed * 125 + 3) % 0x2AAAAB
            t2 = seed & 0xFFFF
            table[idx] = t1 | t2
            idx += 0x100
    return table


CRYPT = _crypt_table()


def hash_string(text: str, kind: int) -> int:
    seed1, seed2 = 0x7FED7FED, 0xEEEEEEEE
    for ch in text.upper().replace("/", "\\").encode("latin-1", "replace"):
        seed1 = (CRYPT[(kind << 8) + ch] ^ (seed1 + seed2)) & 0xFFFFFFFF
        seed2 = (ch + seed1 + seed2 + (seed2 << 5) + 3) & 0xFFFFFFFF
    return seed1


def decrypt(data: bytes, key: int) -> bytes:
    """Decrypt a block of 32-bit words in place semantics; trailing bytes untouched."""
    n = len(data) // 4
    words = list(struct.unpack_from("<%dI" % n, data, 0))
    seed = 0xEEEEEEEE
    for i in range(n):
        seed = (seed + CRYPT[0x400 + (key & 0xFF)]) & 0xFFFFFFFF
        ch = (words[i] ^ (key + seed)) & 0xFFFFFFFF
        words[i] = ch
        key = (((~key << 0x15) + 0x11111111) | (key >> 0x0B)) & 0xFFFFFFFF
        seed = (ch + seed + (seed << 5) + 3) & 0xFFFFFFFF
    out = struct.pack("<%dI" % n, *words)
    return out + data[n * 4:]


# --------------------------------------------------------------------------
# PKWARE DCL explode (the "implode" compression, 0x08)
# --------------------------------------------------------------------------

_LIT_LEN = bytes([
    11, 124, 8, 7, 28, 7, 188, 13, 76, 4, 10, 8, 12, 10, 12, 10, 8, 23, 8, 9, 7, 6, 7, 8, 7, 6, 55,
    8, 23, 24, 12, 11, 7, 9, 11, 12, 6, 7, 22, 5, 7, 24, 6, 11, 9, 6, 7, 22, 7, 11, 38, 7, 9, 8, 25,
    11, 8, 11, 9, 12, 8, 12, 5, 38, 5, 38, 5, 11, 7, 5, 6, 21, 6, 10, 53, 8, 7, 24, 10, 27, 44, 253,
    253, 253, 252, 252, 252, 13, 12, 45, 12, 45, 12, 61, 12, 45, 44, 173])
_LEN_LEN = bytes([2, 35, 36, 53, 38, 23])
_DIST_LEN = bytes([2, 20, 53, 230, 247, 151, 248])
_LEN_BASE = [3, 2, 4, 5, 6, 7, 8, 9, 10, 12, 16, 24, 40, 72, 136, 264]
_LEN_EXTRA = [0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8]


class _Huffman:
    """Canonical Huffman decoding table built from a run-length list of
    code lengths, the way blast.c does it (codes are bit-reversed)."""

    def __init__(self, rep: bytes, n: int):
        lengths = []
        for b in rep:
            count, length = (b >> 4) + 1, b & 15
            lengths += [length] * count
        lengths = lengths[:n]
        self.count = [0] * 16
        for length in lengths:
            self.count[length] += 1
        offs = [0] * 16
        for i in range(1, 15):
            offs[i + 1] = offs[i] + self.count[i]
        self.symbol = [0] * n
        for sym, length in enumerate(lengths):
            if length:
                self.symbol[offs[length]] = sym
                offs[length] += 1


_LITCODE = _Huffman(_LIT_LEN, 256)
_LENCODE = _Huffman(_LEN_LEN, 16)
_DISTCODE = _Huffman(_DIST_LEN, 64)


def explode(data: bytes) -> bytes:
    """Decompress a PKWARE DCL stream."""
    if len(data) < 4:
        raise MPQError("implode stream too short")
    lit, dict_bits = data[0], data[1]
    if lit > 1 or dict_bits < 4 or dict_bits > 6:
        raise MPQError("bad implode header")
    pos, bitbuf, bitcnt = 2, 0, 0
    out = bytearray()
    n = len(data)

    def bits(need):
        nonlocal pos, bitbuf, bitcnt
        val = bitbuf
        while bitcnt < need:
            if pos >= n:
                raise MPQError("implode stream truncated")
            val |= data[pos] << bitcnt
            pos += 1
            bitcnt += 8
        bitbuf = val >> need
        bitcnt -= need
        return val & ((1 << need) - 1)

    def decode(h):
        code = first = index = 0
        length = 1
        while True:
            code |= bits(1) ^ 1
            count = h.count[length]
            if code < first + count:
                return h.symbol[index + (code - first)]
            index += count
            first = (first + count) << 1
            code <<= 1
            length += 1
            if length > 15:
                raise MPQError("bad implode code")

    while True:
        if bits(1):
            sym = decode(_LENCODE)
            length = _LEN_BASE[sym] + bits(_LEN_EXTRA[sym])
            if length == 519:
                break
            sym = decode(_DISTCODE)
            if length == 2:
                dist = (sym << 2) + bits(2) + 1
            else:
                dist = (sym << dict_bits) + bits(dict_bits) + 1
            if dist > len(out):
                raise MPQError("implode distance too far")
            start = len(out) - dist
            for i in range(length):
                out.append(out[start + i])
        else:
            out.append(decode(_LITCODE) if lit else bits(8))
    return bytes(out)


# --------------------------------------------------------------------------
# one archive
# --------------------------------------------------------------------------

def _decompress(data: bytes, expected: int) -> bytes:
    mask = data[0]
    buf = data[1:]
    if mask & 0x40 or mask & 0x80 or mask & 0x01 or mask & 0x20:
        raise MPQError(f"unsupported compression 0x{mask:02x} (audio/huffman/sparse)")
    if mask & 0x10:
        buf = bz2.decompress(buf)
    if mask & 0x02:
        buf = zlib.decompress(buf)
    if mask & 0x08:
        buf = explode(buf)
    if len(buf) != expected:
        raise MPQError(f"decompressed {len(buf)} bytes, expected {expected}")
    return buf


class Archive:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.fh = open(self.path, "rb")
        self.lock = threading.Lock()
        self._read_header()

    def _read_header(self) -> None:
        self.fh.seek(0)
        head = self.fh.read(0x40)
        if head[:4] != b"MPQ\x1a":
            raise MPQError(f"{self.path.name}: no MPQ header at offset 0")
        (header_size, archive_size, version, sector_shift, hash_off, block_off,
         hash_count, block_count) = struct.unpack_from("<IIHHIIII", head, 4)
        self.sector_size = 512 << sector_shift
        hi_block_off = hash_hi = block_hi = 0
        if version >= 1:
            ext_block_off, hash_hi, block_hi = struct.unpack_from("<QHH", head, 0x20)
            hi_block_off = ext_block_off
        self.hash_off = hash_off | (hash_hi << 32)
        self.block_off = block_off | (block_hi << 32)
        self.hash_count, self.block_count = hash_count, block_count
        self.fh.seek(self.hash_off)
        raw = decrypt(self.fh.read(hash_count * 16), hash_string("(hash table)", MPQ_HASH_FILE_KEY))
        self.hashes = [struct.unpack_from("<IIHHI", raw, i * 16) for i in range(hash_count)]
        self.fh.seek(self.block_off)
        raw = decrypt(self.fh.read(block_count * 16), hash_string("(block table)", MPQ_HASH_FILE_KEY))
        self.blocks = [list(struct.unpack_from("<IIII", raw, i * 16)) for i in range(block_count)]
        if hi_block_off:
            self.fh.seek(hi_block_off)
            his = struct.unpack_from("<%dH" % block_count, self.fh.read(block_count * 2), 0)
            for b, hi in zip(self.blocks, his):
                b[0] |= hi << 32

    def find(self, name: str):
        """The block entry for `name`, or None."""
        index = hash_string(name, MPQ_HASH_TABLE_INDEX) & (self.hash_count - 1)
        a, b = hash_string(name, MPQ_HASH_NAME_A), hash_string(name, MPQ_HASH_NAME_B)
        start = index
        while True:
            h = self.hashes[index]
            if h[4] == HASH_EMPTY:
                return None
            if h[0] == a and h[1] == b and h[4] != HASH_DELETED:
                block = self.blocks[h[4]]
                return block if block[3] & FLAG_EXISTS and not block[3] & FLAG_DELETED else None
            index = (index + 1) & (self.hash_count - 1)
            if index == start:
                return None

    def has(self, name: str) -> bool:
        return self.find(name) is not None

    def read(self, name: str) -> bytes:
        block = self.find(name)
        if block is None:
            raise FileNotFoundError(name)
        offset, packed, size, flags = block
        key = 0
        if flags & FLAG_ENCRYPTED:
            base = name.replace("/", "\\").rsplit("\\", 1)[-1]
            key = hash_string(base, MPQ_HASH_FILE_KEY)
            if flags & FLAG_FIX_KEY:
                key = ((key + offset) ^ size) & 0xFFFFFFFF
        with self.lock:
            self.fh.seek(offset)
            raw = self.fh.read(packed)
        compressed = bool(flags & (FLAG_COMPRESS | FLAG_IMPLODE))
        if flags & FLAG_SINGLE_UNIT:
            if flags & FLAG_ENCRYPTED:
                raw = decrypt(raw, key)
            if compressed and packed < size:
                return _decompress(raw, size) if flags & FLAG_COMPRESS else explode(raw[0:])
            return raw[:size]
        sectors = (size + self.sector_size - 1) // self.sector_size
        if not compressed:
            if flags & FLAG_ENCRYPTED:
                out = bytearray()
                for i in range(sectors):
                    chunk = raw[i * self.sector_size:(i + 1) * self.sector_size]
                    out += decrypt(chunk, (key + i) & 0xFFFFFFFF)
                return bytes(out[:size])
            return raw[:size]
        table_len = (sectors + 1) * 4 + (4 if flags & FLAG_SECTOR_CRC else 0)
        table_raw = raw[:table_len]
        if flags & FLAG_ENCRYPTED:
            table_raw = decrypt(table_raw, (key - 1) & 0xFFFFFFFF)
        offsets = struct.unpack_from("<%dI" % (sectors + 1), table_raw, 0)
        out = bytearray()
        remaining = size
        for i in range(sectors):
            chunk = raw[offsets[i]:offsets[i + 1]]
            want = min(self.sector_size, remaining)
            if flags & FLAG_ENCRYPTED:
                chunk = decrypt(chunk, (key + i) & 0xFFFFFFFF)
            if len(chunk) < want:
                chunk = _decompress(chunk, want) if flags & FLAG_COMPRESS else explode(chunk)
            out += chunk[:want]
            remaining -= want
        return bytes(out)

    def listfile(self) -> list[str]:
        try:
            return [l for l in self.read("(listfile)").decode("latin-1").splitlines() if l.strip()]
        except FileNotFoundError:
            return []


# --------------------------------------------------------------------------
# the client: archives stacked in load order
# --------------------------------------------------------------------------

LOAD_ORDER = [
    "common.MPQ", "common-2.MPQ", "expansion.MPQ", "lichking.MPQ",
    "patch.MPQ", "patch-2.MPQ", "patch-3.MPQ",
    "enUS/locale-enUS.MPQ", "enUS/expansion-locale-enUS.MPQ", "enUS/lichking-locale-enUS.MPQ",
    "enUS/patch-enUS.MPQ", "enUS/patch-enUS-2.MPQ", "enUS/patch-enUS-3.MPQ",
]


class Client:
    """Every archive under <root>/Data in load order; later ones win."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.archives: list[Archive] = []
        for rel in LOAD_ORDER:
            path = self.root / "Data" / rel
            if path.is_file():
                self.archives.append(Archive(path))
        if not self.archives:
            raise MPQError(f"no MPQ archives under {self.root / 'Data'}")

    def find(self, name: str) -> Archive | None:
        for archive in reversed(self.archives):
            if archive.has(name):
                return archive
        return None

    def has(self, name: str) -> bool:
        return self.find(name) is not None

    def read(self, name: str) -> bytes:
        archive = self.find(name)
        if archive is None:
            raise FileNotFoundError(name)
        return archive.read(name)

    def names(self, prefix: str = "") -> set:
        """Every path the archives list (from their listfiles), optionally filtered."""
        prefix = prefix.lower().replace("/", "\\")
        out = set()
        for archive in self.archives:
            for name in archive.listfile():
                if name.lower().startswith(prefix):
                    out.add(name)
        return out
