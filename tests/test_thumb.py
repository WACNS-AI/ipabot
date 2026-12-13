"""Tests for worker/thumb.py: CgBI decoding and PNG handling (stdlib only), icon picking, and the
time-boxed thumbnail. The JPEG step needs Pillow (only in the worker image); those tests skip here.

Keep this module's imports to the stdlib and worker/common: tests/e2e_worker.py imports cgbi_png().
"""

import io
import os
import plistlib
import struct
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from unittest import mock

from worker import thumb

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

# Set in CI's worker-image run so the Pillow tests can't skip there unnoticed.
REQUIRE_PIL = os.environ.get("IPABOT_REQUIRE_PIL") == "1"


# ---- building test PNGs ----

def _chunk(ctype, payload):
    return (struct.pack(">I", len(payload)) + ctype + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else (b if pb <= pc else c)


def _filter_row(ft, line, prev, bpp):
    out = bytearray(len(line))
    for i, x in enumerate(line):
        a = line[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        pred = (0, a, b, (a + b) >> 1, _paeth(a, b, c))[ft]
        out[i] = (x - pred) & 0xFF
    return bytes([ft]) + bytes(out)


def pattern(width, height, alpha=True):
    """Straight RGBA test pixels; with alpha, some pixels are see-through."""
    px = bytearray()
    for y in range(height):
        for x in range(width):
            a = 255
            if alpha and (x + y) % 5 == 0:
                a = (0, 128, 200)[(x * y) % 3]
            px += bytes(((x * 37) & 0xFF, (y * 59) & 0xFF, ((x + y) * 11) & 0xFF, a))
    return bytes(px)


def cgbi_png(width, height, rgba, color=6, zlib_header=False, filters=(0, 1, 2, 3, 4),
             ihdr=None):
    """An Apple-style CgBI PNG of straight RGBA pixels: premultiplied BGRA (or BGR for color 2),
    every filter type used in turn, raw deflate in IDAT."""
    bpp = 4 if color == 6 else 3
    data = bytearray()
    for i in range(width * height):
        r, g, b, a = rgba[i * 4:i * 4 + 4]
        if color == 6:
            data += bytes(((b * a + 127) // 255, (g * a + 127) // 255, (r * a + 127) // 255, a))
        else:
            data += bytes((b, g, r))
    stride = width * bpp
    raw = bytearray()
    prev = bytes(stride)
    for y in range(height):
        line = bytes(data[y * stride:(y + 1) * stride])
        raw += _filter_row(filters[y % len(filters)], line, prev, bpp)
        prev = line
    if zlib_header:
        comp = zlib.compress(bytes(raw))
    else:
        co = zlib.compressobj(9, zlib.DEFLATED, -15)
        comp = co.compress(bytes(raw)) + co.flush()
    head = ihdr or struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0)
    return (thumb.PNG_SIG + _chunk(b"CgBI", b"\x50\x00\x20\x06") + _chunk(b"IHDR", head)
            + _chunk(b"IDAT", comp) + _chunk(b"IEND", b""))


def read_png(data):
    """(w, h, RGBA) of a filter-0 RGBA PNG as thumb.encode_png writes it."""
    ihdr = None
    idat = b""
    for ctype, payload in thumb.png_chunks(data):
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", payload)
        elif ctype == b"IDAT":
            idat += payload
    w, h, depth, color = ihdr[:4]
    assert (depth, color) == (8, 6)
    raw = zlib.decompress(idat)
    stride = w * 4
    rows = []
    for y in range(h):
        row = raw[y * (stride + 1):(y + 1) * (stride + 1)]
        assert row[0] == 0
        rows.append(row[1:])
    return w, h, b"".join(rows)


def plain_png(width, height, rgb=(10, 20, 30)):
    return thumb.encode_png(width, height, bytes((*rgb, 255)) * (width * height))


def make_ipa(path, info, files):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        if info is not None:
            zf.writestr("Payload/Game.app/Info.plist", plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        zf.writestr("Payload/Game.app/Game", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        for name, data in files.items():
            zf.writestr(name, data)
    return path


ICONS = {"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["AppIcon60x60"]}}}


class CgbiDecodeTest(unittest.TestCase):
    def close_rgba(self, got, want):
        """Equal, except that premultiplying loses colour where alpha < 255."""
        self.assertEqual(len(got), len(want))
        for i in range(0, len(want), 4):
            a = want[i + 3]
            self.assertEqual(got[i + 3], a, i)
            if a == 255:
                self.assertEqual(got[i:i + 3], want[i:i + 3], i)
            elif a == 0:
                self.assertEqual(got[i:i + 3], b"\0\0\0", i)
            else:
                for k in range(3):
                    self.assertLessEqual(abs(got[i + k] - want[i + k]), 255 // a + 2, (i, k))

    def test_round_trip_every_filter(self):
        w, h = 13, 11
        px = pattern(w, h)
        data = cgbi_png(w, h, px)
        self.assertEqual(thumb.png_info(data[:thumb.HEAD_BYTES]), (w, h, True))
        gw, gh, got = thumb.decode_cgbi(data)
        self.assertEqual((gw, gh), (w, h))
        self.close_rgba(got, px)

    def test_opaque_exact(self):
        w, h = 9, 10
        px = pattern(w, h, alpha=False)
        for ft in range(5):
            self.assertEqual(thumb.decode_cgbi(cgbi_png(w, h, px, filters=(ft,)))[2], px, ft)

    def test_rgb_color_type(self):
        w, h = 7, 6
        px = pattern(w, h, alpha=False)
        self.assertEqual(thumb.decode_cgbi(cgbi_png(w, h, px, color=2))[2], px)

    def test_zlib_stream_accepted(self):
        px = pattern(5, 5, alpha=False)
        self.assertEqual(thumb.decode_cgbi(cgbi_png(5, 5, px, zlib_header=True))[2], px)

    def test_uncrush_gives_normal_png(self):
        w, h = 8, 8
        px = pattern(w, h, alpha=False)
        out = thumb.uncrush(cgbi_png(w, h, px))
        self.assertEqual(thumb.png_info(out[:64]), (w, h, False))
        self.assertNotIn(b"CgBI", out)
        self.assertEqual(read_png(out), (w, h, px))

    def test_normal_png_unchanged(self):
        data = plain_png(4, 3)
        self.assertIs(thumb.uncrush(data), data)
        with self.assertRaises(thumb.ThumbError):
            thumb.decode_cgbi(data)

    def test_encode_png_crc_and_shape(self):
        data = plain_png(3, 2)
        for ctype, payload in thumb.png_chunks(data):
            pass
        pos = 8
        while pos < len(data):
            n = struct.unpack_from(">I", data, pos)[0]
            body = data[pos + 4:pos + 8 + n]
            self.assertEqual(struct.unpack_from(">I", data, pos + 8 + n)[0],
                             zlib.crc32(body) & 0xFFFFFFFF)
            pos += 12 + n
        with self.assertRaises(thumb.ThumbError):
            thumb.encode_png(3, 2, b"\0" * 5)

    def test_too_many_pixels_refused(self):
        big = struct.pack(">IIBBBBB", 5000, 5000, 8, 6, 0, 0, 0)
        data = cgbi_png(2, 2, pattern(2, 2), ihdr=big)
        with self.assertRaises(thumb.ThumbError):
            thumb.decode_cgbi(data)
        with self.assertRaises(thumb.ThumbError):
            thumb.uncrush(data)

    def test_bomb_inflate_is_bounded(self):
        # IHDR says 64 x 64, IDAT inflates to megabytes: only the expected bytes are inflated.
        w = h = 64
        co = zlib.compressobj(9, zlib.DEFLATED, -15)
        comp = co.compress(b"\0" * (50 * 1024 * 1024)) + co.flush()
        data = (thumb.PNG_SIG + _chunk(b"CgBI", b"\x50\x00\x20\x06")
                + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + _chunk(b"IDAT", comp) + _chunk(b"IEND", b""))
        gw, gh, px = thumb.decode_cgbi(data)
        self.assertEqual((gw, gh, len(px)), (w, h, w * h * 4))

    def test_short_data_refused(self):
        w = h = 16
        co = zlib.compressobj(9, zlib.DEFLATED, -15)
        comp = co.compress(b"\0" * 100) + co.flush()
        data = (thumb.PNG_SIG + _chunk(b"CgBI", b"\x50\x00\x20\x06")
                + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + _chunk(b"IDAT", comp) + _chunk(b"IEND", b""))
        with self.assertRaises(thumb.ThumbError):
            thumb.decode_cgbi(data)

    def test_unsupported_and_garbage(self):
        px = pattern(4, 4)
        for ihdr in (struct.pack(">IIBBBBB", 4, 4, 16, 6, 0, 0, 0),
                     struct.pack(">IIBBBBB", 4, 4, 8, 3, 0, 0, 0),
                     struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 1),
                     struct.pack(">IIBBBBB", 0, 4, 8, 6, 0, 0, 0)):
            with self.assertRaises(thumb.ThumbError):
                thumb.decode_cgbi(cgbi_png(4, 4, px, ihdr=ihdr))
        good = cgbi_png(4, 4, px)
        for bad in (b"", b"GIF89a", good[:30], good[:-20], thumb.PNG_SIG + b"\xff\xff\xff\xffIDAT"):
            with self.assertRaises(thumb.ThumbError):
                thumb.decode_cgbi(bad)
            with self.assertRaises(thumb.ThumbError):
                thumb.uncrush(bad)
        # A bad filter byte.
        co = zlib.compressobj(9, zlib.DEFLATED, -15)
        comp = co.compress(b"\x09" + b"\0" * 16 + (b"\0" * 17) * 3) + co.flush()
        data = (thumb.PNG_SIG + _chunk(b"CgBI", b"\x50\x00\x20\x06")
                + _chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0))
                + _chunk(b"IDAT", comp) + _chunk(b"IEND", b""))
        with self.assertRaises(thumb.ThumbError):
            thumb.decode_cgbi(data)

    def test_deadline(self):
        data = cgbi_png(8, 40, pattern(8, 40))
        with self.assertRaises(thumb.ThumbError) as cm:
            thumb.decode_cgbi(data, deadline=time.monotonic() - 1)
        self.assertEqual(str(cm.exception), "time limit")


class IconPickTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ipa = os.path.join(self.dir, "out.ipa")

    def test_largest_cgbi_icon_decoded(self):
        small = cgbi_png(4, 4, pattern(4, 4, alpha=False))
        big = pattern(12, 12, alpha=False)
        make_ipa(self.ipa, ICONS, {
            "Payload/Game.app/AppIcon60x60@2x.png": small,
            "Payload/Game.app/AppIcon60x60@3x.png": cgbi_png(12, 12, big),
            "Payload/Game.app/Other.png": plain_png(50, 50),
            "Payload/Game.app/Sub/AppIcon60x60@9x.png": plain_png(60, 60),
        })
        png = thumb.icon_png(self.ipa)
        self.assertEqual(read_png(png), (12, 12, big))

    def test_ipad_and_legacy_keys(self):
        info = {"CFBundleIcons~ipad": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["Pad"]}},
                "CFBundleIconFile": "Legacy.png"}
        make_ipa(self.ipa, info, {"Payload/Game.app/Legacy.png": plain_png(5, 5),
                                  "Payload/Game.app/Pad76x76@2x~ipad.png": plain_png(7, 7)})
        self.assertEqual(thumb.png_info(thumb.icon_png(self.ipa)[:64])[:2], (7, 7))

    def test_prefer_custom_icon(self):
        info = {"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["AppIcon", "X"]}}}
        make_ipa(self.ipa, info, {
            "Payload/Game.app/AppIcon60x60@3x.png": cgbi_png(20, 20, pattern(20, 20, False)),
            "Payload/Game.app/X60x60@2x.png": plain_png(10, 10),
        })
        self.assertEqual(thumb.png_info(thumb.icon_png(self.ipa)[:64]), (20, 20, False))
        self.assertEqual(thumb.png_info(thumb.icon_png(self.ipa, prefer_custom=True)[:64]),
                         (10, 10, False))

    def test_no_icon(self):
        make_ipa(self.ipa, {"CFBundleName": "G"}, {"Payload/Game.app/AppIcon60x60@2x.png":
                                                  plain_png(4, 4)})
        self.assertIsNone(thumb.icon_png(self.ipa))
        make_ipa(self.ipa, ICONS, {})
        self.assertIsNone(thumb.icon_png(self.ipa))
        make_ipa(self.ipa, None, {"Payload/Game.app/AppIcon60x60@2x.png": plain_png(4, 4)})
        self.assertIsNone(thumb.icon_png(self.ipa))
        make_ipa(self.ipa, ICONS, {"Payload/Game.app/AppIcon60x60@2x.png": b"not a png"})
        self.assertIsNone(thumb.icon_png(self.ipa))

    def test_bad_info_plist(self):
        with zipfile.ZipFile(self.ipa, "w") as zf:
            zf.writestr("Payload/Game.app/Info.plist", b"garbage")
            zf.writestr("Payload/Game.app/AppIcon60x60@2x.png", plain_png(4, 4))
        self.assertIsNone(thumb.icon_png(self.ipa))

    def test_oversized_members_skipped(self):
        huge = plain_png(4, 4) + b"\0" * (thumb.MAX_MEMBER + 1)  # trailing bytes after IEND
        make_ipa(self.ipa, ICONS, {"Payload/Game.app/AppIcon60x60@3x.png": huge,
                                   "Payload/Game.app/AppIcon60x60@2x.png": plain_png(3, 3)})
        self.assertEqual(thumb.png_info(thumb.icon_png(self.ipa)[:64])[:2], (3, 3))
        big = struct.pack(">IIBBBBB", 4097, 4096, 8, 6, 0, 0, 0)
        make_ipa(self.ipa, ICONS, {
            "Payload/Game.app/AppIcon60x60@3x.png": cgbi_png(2, 2, pattern(2, 2), ihdr=big)})
        self.assertIsNone(thumb.icon_png(self.ipa))

    def test_not_a_zip_raises(self):
        with open(self.ipa, "wb") as f:
            f.write(b"ipa!")
        with self.assertRaises(zipfile.BadZipFile):
            thumb.icon_png(self.ipa)


class MakeThumbTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ipa = make_ipa(os.path.join(self.dir, "out.ipa"), ICONS, {
            "Payload/Game.app/AppIcon60x60@2x.png": cgbi_png(6, 6, pattern(6, 6))})
        self.dest = os.path.join(self.dir, "thumb.jpg")

    def leftovers(self):
        return sorted(n for n in os.listdir(self.dir) if n != "out.ipa")

    def test_written_with_fake_jpeg(self):
        with mock.patch.object(thumb, "to_jpeg", lambda png: b"JPEG" + png[:4]):
            self.assertEqual(thumb.make_thumb(self.ipa, self.dest), (True, "ok"))
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"JPEG" + thumb.PNG_SIG[:4])
        self.assertEqual(self.leftovers(), ["thumb.jpg"])

    def test_never_raises(self):
        for exc in (RuntimeError("x"), MemoryError(), thumb.ThumbError("bad"), ImportError("PIL")):
            def boom(png, exc=exc):
                raise exc
            with mock.patch.object(thumb, "to_jpeg", boom):
                made, why = thumb.make_thumb(self.ipa, self.dest)
            self.assertFalse(made)
            self.assertNotIn(self.dir, why)
            self.assertEqual(self.leftovers(), [])

    def test_not_a_zip(self):
        with open(self.ipa, "wb") as f:
            f.write(b"ipa!")
        self.assertEqual(thumb.make_thumb(self.ipa, self.dest), (False, "BadZipFile"))
        self.assertEqual(self.leftovers(), [])

    def test_no_icon(self):
        make_ipa(self.ipa, {}, {})
        self.assertEqual(thumb.make_thumb(self.ipa, self.dest), (False, "no_icon"))

    def test_time_box(self):
        release = threading.Event()

        def slow(*a, **k):
            release.wait(5)
            return b"late"

        with mock.patch.object(thumb, "thumb_bytes", slow):
            t0 = time.monotonic()
            self.assertEqual(thumb.make_thumb(self.ipa, self.dest, limit=0.1), (False, "timeout"))
            self.assertLess(time.monotonic() - t0, 2)
            release.set()
            for t in threading.enumerate():
                if t.name == "thumb":
                    t.join(5)
        self.assertEqual(self.leftovers(), [])

    @unittest.skipUnless(HAVE_PIL, "needs Pillow (worker image only)")
    def test_real_jpeg(self):
        from PIL import Image
        make_ipa(self.ipa, ICONS, {
            "Payload/Game.app/AppIcon60x60@3x.png": cgbi_png(90, 60, pattern(90, 60))})
        self.assertEqual(thumb.make_thumb(self.ipa, self.dest), (True, "ok"))
        self.assertLessEqual(os.path.getsize(self.dest), thumb.MAX_JPEG)
        with Image.open(self.dest) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.mode, "RGB")
            self.assertEqual(im.size, (90, 60))

    @unittest.skipUnless(HAVE_PIL, "needs Pillow (worker image only)")
    def test_real_jpeg_downscaled_and_small(self):
        from PIL import Image
        buf = io.BytesIO()
        noise = Image.frombytes("RGB", (1024, 1024), os.urandom(1024 * 1024 * 3))
        noise.save(buf, "PNG")
        self.assertGreater(buf.tell(), thumb.MAX_JPEG)
        jpeg = thumb.to_jpeg(buf.getvalue())
        self.assertLessEqual(len(jpeg), thumb.MAX_JPEG)
        with Image.open(io.BytesIO(jpeg)) as im:
            self.assertLessEqual(max(im.size), thumb.SIDE)


    @unittest.skipUnless(REQUIRE_PIL, "only where Pillow must be present (the worker image)")
    def test_pil_is_there(self):
        self.assertTrue(HAVE_PIL, "Pillow is missing, so the JPEG tests skipped")


@unittest.skipUnless(HAVE_PIL, "needs Pillow (worker image only)")
class ToJpegTest(unittest.TestCase):
    @staticmethod
    def png(im):
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()

    @staticmethod
    def noise(side=thumb.SIDE):
        from PIL import Image
        return Image.frombytes("RGB", (side, side), os.urandom(side * side * 3))

    @staticmethod
    def jpeg_size(im, q):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True)
        return buf.tell()

    def test_lowers_quality_until_it_fits(self):
        from PIL import Image
        im = self.noise()
        first, last = self.jpeg_size(im, thumb.QUALITIES[0]), self.jpeg_size(im, thumb.QUALITIES[-1])
        self.assertLess(last, first)
        limit = (first + last) // 2
        with mock.patch.object(thumb, "MAX_JPEG", limit):
            jpeg = thumb.to_jpeg(self.png(im))
        # The first quality was too big for the limit, so a later one was used.
        self.assertLessEqual(len(jpeg), limit)
        with Image.open(io.BytesIO(jpeg)) as out:
            self.assertEqual(out.format, "JPEG")
            self.assertEqual(out.size, (thumb.SIDE, thumb.SIDE))

    def test_too_big_at_every_quality(self):
        with mock.patch.object(thumb, "MAX_JPEG", 100):
            with self.assertRaises(thumb.ThumbError):
                thumb.to_jpeg(self.png(self.noise(64)))

    def flat(self, im):
        from PIL import Image
        with Image.open(io.BytesIO(thumb.to_jpeg(self.png(im)))) as out:
            self.assertEqual(out.mode, "RGB")
            return out.getpixel((out.width // 2, out.height // 2))

    def assert_white(self, px):
        for c in px:
            self.assertGreaterEqual(c, 245, px)

    def test_transparent_rgba_on_white(self):
        from PIL import Image
        self.assert_white(self.flat(Image.new("RGBA", (40, 40), (0, 0, 0, 0))))

    def test_transparent_la_on_white(self):
        from PIL import Image
        self.assert_white(self.flat(Image.new("LA", (40, 40), (0, 0))))

    def test_palette_with_transparency_on_white(self):
        from PIL import Image
        im = Image.new("P", (40, 40), 0)
        im.putpalette([0, 0, 0] + [255, 0, 0] * 255)
        im.info["transparency"] = 0
        self.assert_white(self.flat(im))

    def test_opaque_palette_keeps_its_colour(self):
        from PIL import Image
        im = Image.new("P", (40, 40), 1)
        im.putpalette([0, 0, 0] + [255, 0, 0] * 255)
        r, g, b = self.flat(im)
        self.assertGreater(r, 200)
        self.assertLess(g, 60)
        self.assertLess(b, 60)


if __name__ == "__main__":
    unittest.main()
