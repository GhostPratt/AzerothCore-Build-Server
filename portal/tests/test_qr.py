import unittest

from portal.tests import _path  # noqa: F401
from portal import qr

FINDER = [[1, 1, 1, 1, 1, 1, 1], [1, 0, 0, 0, 0, 0, 1], [1, 0, 1, 1, 1, 0, 1], [1, 0, 1, 1, 1, 0, 1],
          [1, 0, 1, 1, 1, 0, 1], [1, 0, 0, 0, 0, 0, 1], [1, 1, 1, 1, 1, 1, 1]]


class QrTest(unittest.TestCase):
    def test_reed_solomon_known_vector(self):
        # the "HELLO WORLD" 1-M example: 16 data codewords, 10 error-correction codewords
        data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17]
        self.assertEqual(qr.rs_remainder(data, 10), [196, 35, 39, 119, 235, 215, 231, 226, 93, 23])

    def test_bch(self):
        self.assertEqual(qr._bch_format(0b01000), 0b111011111000100)     # level L, mask 0
        self.assertEqual(qr._bch_format(0b00000), 0b101010000010010)     # level M, mask 0
        self.assertEqual(qr._bch_version(7), 0b000111110010010100)

    def test_alignment_and_version(self):
        self.assertEqual(qr.alignment_positions(1), [])
        self.assertEqual(qr.alignment_positions(2), [6, 18])
        self.assertEqual(qr.alignment_positions(7), [6, 22, 38])
        self.assertEqual(qr.alignment_positions(10), [6, 28, 50])
        self.assertEqual([qr.data_capacity(v) for v in range(1, 11)],
                         [19, 34, 55, 80, 108, 136, 156, 194, 232, 274])
        self.assertEqual(qr.choose_version(17), 1)
        self.assertEqual(qr.choose_version(18), 2)
        self.assertEqual(qr.choose_version(271), 10)
        with self.assertRaises(ValueError):
            qr.choose_version(272)

    def test_codewords_small(self):
        # "HELLO" in byte mode, version 1-L: 0100 00000101 then the bytes, terminator, pad
        cw = qr.codewords(b"HELLO", 1)
        self.assertEqual(len(cw), 26)
        self.assertEqual(cw[:8], [0x40, 0x54, 0x84, 0x54, 0xC4, 0xC4, 0xF0, 0xEC])
        self.assertEqual(cw[8:19], [0x11, 0xEC] * 5 + [0x11])
        self.assertEqual(cw[19:], qr.rs_remainder(cw[:19], 7))

    def test_interleaving_two_blocks(self):
        payload = bytes(range(100))
        cw = qr.codewords(payload, 6)                      # 2 blocks of 68 data + 18 ec
        self.assertEqual(len(cw), 172)
        blocks = [cw[0:136:2], cw[1:136:2]]
        self.assertEqual(blocks[0][:5], [0x46, 0x40, 0x00, 0x10, 0x20])   # 0100, 100 in 8 bits, 00 01 02...
        for b, block in enumerate(blocks):
            self.assertEqual(cw[136 + b:172:2], qr.rs_remainder(block, 18))

    def test_matrix_structure(self):
        for text in ("x", "otpauth://totp/A:B?secret=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567&issuer=A",
                     "y" * 200):
            m = qr.encode(text)
            n = len(m)
            self.assertEqual(n, qr.choose_version(len(text)) * 4 + 17)
            for oy, ox in ((0, 0), (0, n - 7), (n - 7, 0)):
                for y in range(7):
                    for x in range(7):
                        self.assertEqual(m[oy + y][ox + x], bool(FINDER[y][x]))
            for i in range(8, n - 8):
                self.assertEqual(m[6][i], i % 2 == 0)
                self.assertEqual(m[i][6], i % 2 == 0)
            self.assertTrue(m[n - 8][8])                   # the dark module
            dark = sum(v for row in m for v in row)
            self.assertTrue(0.3 < dark / (n * n) < 0.7)

    def test_svg(self):
        s = qr.svg("hello")
        self.assertTrue(s.startswith('<svg class="qr"'))
        self.assertIn('<path d="M', s)
        self.assertIn("</svg>", s)


if __name__ == "__main__":
    unittest.main()
