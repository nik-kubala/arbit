"""Pixel and bounds checks for pilot audit markers, without an image dependency."""
import struct
import unittest
import zlib
from unittest.mock import patch

from . import pilot_audit as audit


def png(w, h, channels, raw):
    header = struct.pack('>IIBBBBB', w, h, 8, 2 if channels == 3 else 6, 0, 0, 0)
    return (audit.PNG_MAGIC + audit._png_chunk(b'IHDR', header)
            + audit._png_chunk(b'IDAT', zlib.compress(raw)) + audit._png_chunk(b'IEND', b''))


def filtered(rows, channels, filters):
    above = bytes(len(rows[0]))
    raw = bytearray()
    for row, kind in zip(rows, filters, strict=True):
        raw.append(kind)
        for i, value in enumerate(row):
            left = row[i - channels] if i >= channels else 0
            upper = above[i]
            corner = above[i - channels] if i >= channels else 0
            paeth = min((left, upper, corner), key=lambda v: abs(left + upper - corner - v))
            pred = (0, left, upper, (left + upper) // 2, paeth)[kind]
            raw.append((value - pred) % 256)
        above = row
    return raw


class TestPilotRing(unittest.TestCase):
    def test_exact_pixels(self):
        for c in (3, 4):
            for w, h in ((1, 1), (4, 9), (57, 55)):
                filters = ([2, 1, 2, 2, 4, 3, 0, 2, 4] * 7)[:h]
                rows = []
                for y, kind in enumerate(filters):
                    if kind == 2 and y % 9 != 3:
                        rows.append(rows[-1] if y else bytes(w * c))
                    else:
                        rows.append(bytes((x * 53 + y * 97) % 256 for x in range(w * c)))
                source = png(w, h, c, filtered(rows, c, filters))
                for x, y in ((0, 0), (0, h-1), (w-1, 0), (w-1, h-1), (w//2, h//2)):
                    with self.subTest(channels=c, size=(w, h), click=(x, y)):
                        expected = bytearray()
                        for j, row in enumerate(rows):
                            expected.append(0)
                            for i in range(w):
                                d = (i-x)**2 + (j-y)**2
                                mark = d == 0 if w <= 4 else d <= 4 or 225 <= d <= 324
                                expected.extend(b'\xff\x20\x20\xff'[:c] if mark else row[i*c:i*c+c])
                        self.assertEqual(audit._render_red_ring_png(source, x, y), png(w, h, c, expected))

    def test_invalid_images_and_bounds(self):
        source = png(1, 1, 3, bytes(4))
        bad_crc = bytearray(source)
        bad_crc[32] ^= 1
        for bad in (source[:-12], bad_crc, source + b'x', png(1, 1, 3, b'\x05abc'),
                    png(1, 1, 3, bytes(3)), png(1, 1, 3, bytes(100000)),
                    png(8193, 1, 3, b''), png(4096, 4096, 4, b'')):
            with self.subTest(size=len(bad)):
                self.assertIsNone(audit._render_red_ring_png(bad, 0, 0))
        with patch.object(audit, 'MAX_SCREENSHOT_BYTES', len(source) - 1):
            self.assertIsNone(audit._render_red_ring_png(source, 0, 0))
        source = png(80, 80, 3, bytes(80 * 241))
        marked = audit._render_red_ring_png(source, 0, 0)
        self.assertGreater(len(marked), len(source))
        with patch.object(audit, 'MAX_SCREENSHOT_BYTES', len(marked) - 1):
            self.assertIsNone(audit._render_red_ring_png(source, 0, 0))
