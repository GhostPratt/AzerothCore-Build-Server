"""
A QR code encoder for the 2FA setup page - byte mode, error correction level
L, versions 1 to 10 (up to 271 bytes), rendered as inline SVG. Pure standard
library, because the portal has no dependencies and the only thing it ever
encodes is an otpauth:// URI of about a hundred characters.

ISO/IEC 18004 by the book: Reed-Solomon over GF(2^8) with the 0x11D
polynomial, the eight data masks scored with the four penalty rules, format
information BCH(15,5) and version information BCH(18,6). The tables below
cover level L only.
"""

from __future__ import annotations

# (error-correction codewords per block, number of blocks) per version, level L
EC_L = {1: (7, 1), 2: (10, 1), 3: (15, 1), 4: (20, 1), 5: (26, 1),
        6: (18, 2), 7: (20, 2), 8: (24, 2), 9: (30, 2), 10: (18, 4)}
TOTAL_CODEWORDS = {1: 26, 2: 44, 3: 70, 4: 100, 5: 134, 6: 172, 7: 196, 8: 242, 9: 292, 10: 346}
MAX_VERSION = 10

# -- Galois field --------------------------------------------------------------

_EXP = [0] * 512
_LOG = [0] * 256
_v = 1
for _i in range(255):
    _EXP[_i] = _v
    _LOG[_v] = _i
    _v <<= 1
    if _v & 0x100:
        _v ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def rs_generator(n: int) -> list[int]:
    """Coefficients of the degree-n generator polynomial, highest power first,
    without the leading 1: the product of (x - a^i) for i in 0..n-1."""
    poly = [0] * (n - 1) + [1]
    root = 1
    for _ in range(n):
        for j in range(n):
            poly[j] = _mul(poly[j], root)
            if j + 1 < n:
                poly[j] ^= poly[j + 1]
        root = _mul(root, 2)
    return poly


def rs_remainder(data: list[int], n: int) -> list[int]:
    """The n error-correction codewords for one block."""
    gen = rs_generator(n)
    rem = [0] * n
    for byte in data:
        factor = byte ^ rem.pop(0)
        rem.append(0)
        for i, coef in enumerate(gen):
            rem[i] ^= _mul(coef, factor)
    return rem


# -- codewords -----------------------------------------------------------------

def data_capacity(version: int) -> int:
    ec, blocks = EC_L[version]
    return TOTAL_CODEWORDS[version] - ec * blocks


def choose_version(length: int) -> int:
    for v in range(1, MAX_VERSION + 1):
        count_bits = 8 if v <= 9 else 16
        if 4 + count_bits + 8 * length <= 8 * data_capacity(v):
            return v
    raise ValueError("too long for a version-10 QR code")


def codewords(payload: bytes, version: int) -> list[int]:
    bits: list[int] = []

    def put(value: int, width: int) -> None:
        bits.extend((value >> (width - 1 - i)) & 1 for i in range(width))

    put(0b0100, 4)                                   # byte mode
    put(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        put(byte, 8)
    capacity = data_capacity(version) * 8
    put(0, min(4, capacity - len(bits)))             # terminator
    while len(bits) % 8:
        bits.append(0)
    data = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    while len(data) < data_capacity(version):
        data.append(pad[(len(data) - len(bits) // 8) % 2])

    ec_count, blocks_n = EC_L[version]
    short_len = data_capacity(version) // blocks_n
    long_blocks = data_capacity(version) % blocks_n   # the last ones are one longer
    blocks, pos = [], 0
    for b in range(blocks_n):
        size = short_len + (1 if b >= blocks_n - long_blocks else 0)
        blocks.append(data[pos:pos + size])
        pos += size
    ecs = [rs_remainder(block, ec_count) for block in blocks]

    out: list[int] = []
    for i in range(max(len(b) for b in blocks)):
        out.extend(block[i] for block in blocks if i < len(block))
    for i in range(ec_count):
        out.extend(ec[i] for ec in ecs)
    return out


# -- the matrix ----------------------------------------------------------------

def alignment_positions(version: int) -> list[int]:
    if version == 1:
        return []
    count = version // 7 + 2
    size = version * 4 + 17
    step = (version * 8 + count * 3 + 5) // (count * 4 - 4) * 2
    result = [6]
    pos = size - 7
    for _ in range(count - 1):
        result.append(pos)
        pos -= step
    return sorted(result)


def _bch_format(data: int) -> int:
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


class Matrix:
    def __init__(self, version: int):
        self.version = version
        self.size = version * 4 + 17
        self.modules = [[False] * self.size for _ in range(self.size)]
        self.function = [[False] * self.size for _ in range(self.size)]

    def set_function(self, x: int, y: int, dark: bool) -> None:
        self.modules[y][x] = dark
        self.function[y][x] = True

    def draw_finder(self, cx: int, cy: int) -> None:
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < self.size and 0 <= y < self.size:
                    d = max(abs(dx), abs(dy))
                    self.set_function(x, y, d not in (2, 4))

    def draw_alignment(self, cx: int, cy: int) -> None:
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                self.set_function(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def draw_function_patterns(self) -> None:
        for i in range(self.size):
            self.set_function(6, i, i % 2 == 0)
            self.set_function(i, 6, i % 2 == 0)
        self.draw_finder(3, 3)
        self.draw_finder(self.size - 4, 3)
        self.draw_finder(3, self.size - 4)
        pos = alignment_positions(self.version)
        for i, ax in enumerate(pos):
            for j, ay in enumerate(pos):
                if (i, j) in ((0, 0), (0, len(pos) - 1), (len(pos) - 1, 0)):
                    continue
                self.draw_alignment(ax, ay)
        self.draw_format(0)              # reserve the cells; rewritten after masking
        self.draw_version()

    def draw_format(self, mask: int) -> None:
        bits = _bch_format((1 << 3) | mask)          # level L = 01
        bit = lambda i: (bits >> i) & 1 == 1         # noqa: E731
        for i in range(6):
            self.set_function(8, i, bit(i))
        self.set_function(8, 7, bit(6))
        self.set_function(8, 8, bit(7))
        self.set_function(7, 8, bit(8))
        for i in range(9, 15):
            self.set_function(14 - i, 8, bit(i))
        for i in range(8):
            self.set_function(self.size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.set_function(8, self.size - 15 + i, bit(i))
        self.set_function(8, self.size - 8, True)    # the dark module

    def draw_version(self) -> None:
        if self.version < 7:
            return
        bits = _bch_version(self.version)
        for i in range(18):
            dark = (bits >> i) & 1 == 1
            a, b = self.size - 11 + i % 3, i // 3
            self.set_function(a, b, dark)
            self.set_function(b, a, dark)

    def place(self, data: list[int]) -> None:
        i = 0
        total = len(data) * 8
        right = self.size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(self.size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = self.size - 1 - vert if upward else vert
                    if not self.function[y][x] and i < total:
                        self.modules[y][x] = (data[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        for y in range(self.size):
            for x in range(self.size):
                if self.function[y][x]:
                    continue
                invert = {
                    0: (x + y) % 2 == 0,
                    1: y % 2 == 0,
                    2: x % 3 == 0,
                    3: (x + y) % 3 == 0,
                    4: (x // 3 + y // 2) % 2 == 0,
                    5: x * y % 2 + x * y % 3 == 0,
                    6: (x * y % 2 + x * y % 3) % 2 == 0,
                    7: ((x + y) % 2 + x * y % 3) % 2 == 0,
                }[mask]
                if invert:
                    self.modules[y][x] = not self.modules[y][x]

    def penalty(self) -> int:
        n = self.size
        m = self.modules
        score = 0
        for line_set in (m, [list(col) for col in zip(*m)]):
            for line in line_set:
                run_color, run = None, 0
                history = [0] * 7
                for x in range(n + 1):
                    color = line[x] if x < n else None
                    if color == run_color:
                        run += 1
                        continue
                    if run >= 5:
                        score += 3 + run - 5
                    history = history[1:] + [run]
                    if run_color is False or x == n:
                        # a light run just ended: check for 1:1:3:1:1 with light 4 on a side
                        pass
                    run_color, run = color, 1
                # finder-like pattern: dark 1, light 1, dark 3, light 1, dark 1, with >= 4 light either side
                runs = []
                color, count = line[0], 0
                for v in line:
                    if v == color:
                        count += 1
                    else:
                        runs.append((color, count))
                        color, count = v, 1
                runs.append((color, count))
                for k in range(len(runs) - 4):
                    seg = runs[k:k + 5]
                    if [c for c, _ in seg] != [True, False, True, False, True]:
                        continue
                    a = seg[0][1]
                    if [c for _, c in seg] != [a, a, 3 * a, a, a]:
                        continue
                    before = runs[k - 1][1] if k > 0 else 0
                    after = runs[k + 5][1] if k + 5 < len(runs) else 0
                    if before >= 4 * a or after >= 4 * a or k == 0 or k + 5 == len(runs):
                        score += 40
        for y in range(n - 1):
            for x in range(n - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(v for row in m for v in row)
        total = n * n
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        score += k * 10
        return score


def encode(text: str) -> list[list[bool]]:
    payload = text.encode("utf-8")
    version = choose_version(len(payload))
    data = codewords(payload, version)
    best, best_score = None, None
    for mask in range(8):
        mx = Matrix(version)
        mx.draw_function_patterns()
        mx.place(data)
        mx.apply_mask(mask)
        mx.draw_format(mask)
        score = mx.penalty()
        if best_score is None or score < best_score:
            best, best_score = mx, score
    return best.modules


def svg(text: str, scale: int = 4, quiet: int = 4, css_class: str = "qr") -> str:
    """The code as an inline <svg>, dark modules as one path, four-module quiet zone."""
    modules = encode(text)
    n = len(modules)
    side = (n + 2 * quiet) * scale
    parts = []
    for y, row in enumerate(modules):
        x = 0
        while x < n:
            if not row[x]:
                x += 1
                continue
            start = x
            while x < n and row[x]:
                x += 1
            parts.append(f"M{(start + quiet) * scale} {(y + quiet) * scale}h{(x - start) * scale}v{scale}h-{(x - start) * scale}z")
    return (f'<svg class="{css_class}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {side} {side}" '
            f'width="{side}" height="{side}" role="img" aria-label="QR code" shape-rendering="crispEdges">'
            f'<rect width="{side}" height="{side}" fill="#fff"/>'
            f'<path d="{"".join(parts)}" fill="#000"/></svg>')
