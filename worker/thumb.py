"""The app's icon as the Telegram thumbnail: out/thumb.jpg, made from the patched .ipa.

Best effort and bounded: the icon is picked from Info.plist (CFBundleIcons), read from the zip
with size caps, Apple's CgBI ("crushed") PNGs are turned back into normal PNGs here (stdlib only),
and Pillow (imported lazily; only the worker image has it) makes a small JPEG. Any problem means
no thumbnail; it never fails the job, and the whole thing is time-boxed.
"""

from __future__ import annotations

import io
import os
import re
import struct
import threading
import time
import zipfile
import zlib
from typing import Optional

from common import plistcheck

MIB = 1024 * 1024
MAX_MEMBER = 2 * MIB            # an icon PNG, compressed and uncompressed
MAX_INFO_PLIST = MIB
MAX_PIXELS = 4096 * 4096
MAX_NAMES = 32                  # icon base names taken from Info.plist
MAX_CANDIDATES = 64             # PNG members looked at
HEAD_BYTES = 64                 # enough for the signature, a CgBI chunk and IHDR
SIDE = 320                      # Telegram: thumbnail at most 320 x 320
MAX_JPEG = 200 * 1024           # Telegram: thumbnail at most 200 KB
QUALITIES = (85, 75, 65, 55, 45, 35)
TIME_LIMIT = 5.0

PNG_SIG = b"\x89PNG\r\n\x1a\n"
_INFO_RE = re.compile(r"^(Payload/[^/]+\.app/)Info\.plist$")


class ThumbError(Exception):
    """Why no thumbnail was made (the message is a fixed, short text)."""


def _check_deadline(deadline: Optional[float]) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise ThumbError("time limit")


# ---- PNG chunks (stdlib) ----

def png_chunks(data: bytes, stop_at_idat: bool = False):
    """Yield (type, payload) for each chunk of a PNG. Raises ThumbError on a malformed file.

    stop_at_idat stops before the first IDAT (for header-only reads of a truncated prefix)."""
    if not data.startswith(PNG_SIG):
        raise ThumbError("not a PNG")
    pos = len(PNG_SIG)
    while True:
        if pos + 8 > len(data):
            raise ThumbError("truncated PNG")
        length, ctype = struct.unpack_from(">I4s", data, pos)
        if stop_at_idat and ctype == b"IDAT":
            return
        end = pos + 8 + length + 4
        if length > len(data) or end > len(data):
            raise ThumbError("truncated PNG")
        yield ctype, data[pos + 8:pos + 8 + length]
        if ctype == b"IEND":
            return
        pos = end


def _chunk(ctype: bytes, payload: bytes) -> bytes:
    return (struct.pack(">I", len(payload)) + ctype + payload
            + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF))


def png_info(head: bytes) -> tuple[int, int, bool]:
    """(width, height, is_cgbi) from the start of a PNG (IHDR, and a CgBI chunk before it)."""
    cgbi = False
    for ctype, payload in png_chunks(head, stop_at_idat=True):
        if ctype == b"CgBI":
            cgbi = True
        elif ctype == b"IHDR":
            if len(payload) != 13:
                raise ThumbError("bad IHDR")
            w, h = struct.unpack(">II", payload[:8])
            if w <= 0 or h <= 0:
                raise ThumbError("bad IHDR")
            return w, h, cgbi
        else:
            break
    raise ThumbError("no IHDR")


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """A normal 8-bit RGBA PNG (filter 0 on every row)."""
    stride = width * 4
    if len(rgba) != stride * height:
        raise ThumbError("bad pixel buffer")
    raw = b"".join(b"\0" + rgba[y * stride:(y + 1) * stride] for y in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 6))
            + _chunk(b"IEND", b""))


def _unfilter(raw: bytes, width: int, height: int, bpp: int,
              deadline: Optional[float]) -> bytearray:
    stride = width * bpp
    out = bytearray(stride * height)
    prev = bytearray(stride)
    pos = 0
    for y in range(height):
        if y % 16 == 0:
            _check_deadline(deadline)
        ft = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ft == 0:
            pass
        elif ft == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif ft == 2:  # Up
            line = bytearray((a + b) & 0xFF for a, b in zip(line, prev))
        elif ft == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ft == 4:  # Paeth
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        else:
            raise ThumbError("bad filter")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return out


def decode_cgbi(data: bytes, deadline: Optional[float] = None) -> tuple[int, int, bytes]:
    """Decode an Apple CgBI PNG to (width, height, straight RGBA bytes).

    CgBI: raw deflate (no zlib header) in IDAT, BGRA byte order, premultiplied alpha.
    Only 8-bit RGBA / RGB, non-interlaced images (what Xcode writes) are accepted."""
    ihdr = None
    cgbi = False
    idat: list[bytes] = []
    size = 0
    for ctype, payload in png_chunks(data):
        if ctype == b"CgBI":
            cgbi = True
        elif ctype == b"IHDR":
            ihdr = payload
        elif ctype == b"IDAT":
            size += len(payload)
            if size > MAX_MEMBER:
                raise ThumbError("too big")
            idat.append(payload)
    if not cgbi:
        raise ThumbError("not CgBI")
    if ihdr is None or len(ihdr) != 13:
        raise ThumbError("bad IHDR")
    w, h, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", ihdr)
    if w <= 0 or h <= 0 or w * h > MAX_PIXELS:
        raise ThumbError("too many pixels")
    if depth != 8 or color not in (2, 6) or comp != 0 or filt != 0 or interlace != 0:
        raise ThumbError("unsupported PNG")
    bpp = 4 if color == 6 else 3
    expected = h * (1 + w * bpp)
    blob = b"".join(idat)
    raw = b""
    for wbits in (-15, 15):  # CgBI is raw deflate; accept a zlib stream too
        try:
            d = zlib.decompressobj(wbits)
            raw = d.decompress(blob, expected)
            break
        except zlib.error:
            raw = b""
    if len(raw) != expected:
        raise ThumbError("bad image data")
    _check_deadline(deadline)
    px = _unfilter(raw, w, h, bpp, deadline)
    px[0::bpp], px[2::bpp] = px[2::bpp], px[0::bpp]  # BGR(A) -> RGB(A)
    if bpp == 3:
        rgba = bytearray(w * h * 4)
        rgba[0::4], rgba[1::4], rgba[2::4] = px[0::3], px[1::3], px[2::3]
        rgba[3::4] = b"\xff" * (w * h)
        return w, h, bytes(rgba)
    alpha = px[3::4]
    if alpha and min(alpha) < 255:  # undo the premultiplication
        for n, a in enumerate(alpha):
            if a == 255:
                continue
            if n % 65536 == 0:
                _check_deadline(deadline)
            i = n * 4
            if a == 0:
                px[i] = px[i + 1] = px[i + 2] = 0
            else:
                px[i] = min(255, (px[i] * 255 + a // 2) // a)
                px[i + 1] = min(255, (px[i + 1] * 255 + a // 2) // a)
                px[i + 2] = min(255, (px[i + 2] * 255 + a // 2) // a)
    return w, h, bytes(px)


def uncrush(data: bytes, deadline: Optional[float] = None) -> bytes:
    """A normal PNG: CgBI files are decoded and re-encoded, others are returned unchanged."""
    w, h, cgbi = png_info(data[:HEAD_BYTES])
    if w * h > MAX_PIXELS:
        raise ThumbError("too many pixels")
    if not cgbi:
        return data
    return encode_png(*decode_cgbi(data, deadline))


# ---- picking the icon from the .ipa (stdlib) ----

def _icon_names(info: dict) -> list[str]:
    names: list[str] = []

    def add(value) -> None:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            return
        for n in value:
            if isinstance(n, str) and n and "/" not in n and "\\" not in n and len(n) <= 128:
                if n.lower().endswith(".png"):
                    n = n[:-4]
                if n and n not in names and len(names) < MAX_NAMES:
                    names.append(n)

    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        icons = info.get(key)
        if isinstance(icons, dict):
            primary = icons.get("CFBundlePrimaryIcon")
            if isinstance(primary, dict):
                add(primary.get("CFBundleIconFiles"))
    add(info.get("CFBundleIconFiles"))
    add(info.get("CFBundleIconFile"))
    return names


def _read(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, limit: int) -> bytes:
    if zi.flag_bits & 0x1 or zi.file_size > limit or zi.compress_size > limit:
        raise ThumbError("member too big")
    with zf.open(zi) as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ThumbError("member too big")
    return data


def icon_png(ipa_path: str, prefer_custom: bool = False,
             deadline: Optional[float] = None) -> Optional[bytes]:
    """A normal PNG of the app's icon from the .ipa, or None when there is none to use.

    prefer_custom: the user set an icon; cyan writes it as a normal PNG, while the app's own
    (Xcode) icons are CgBI, so a non-CgBI candidate is preferred."""
    with zipfile.ZipFile(ipa_path) as zf:
        infos = [zi for zi in zf.infolist() if _INFO_RE.match(zi.filename)]
        if len(infos) != 1:
            return None
        prefix = _INFO_RE.match(infos[0].filename).group(1)
        try:
            info = plistcheck.load_plist_dict(_read(zf, infos[0], MAX_INFO_PLIST),
                                              max_bytes=MAX_INFO_PLIST, max_keys=4096,
                                              max_depth=32)
        except plistcheck.PlistError:
            return None
        names = _icon_names(info)
        if not names:
            return None
        cands = []
        for zi in zf.infolist():
            fn = zi.filename
            if not fn.startswith(prefix):
                continue
            rest = fn[len(prefix):]
            if "/" in rest or not rest.lower().endswith(".png"):
                continue
            if any(rest.startswith(n) for n in names):
                cands.append(zi)
                if len(cands) >= MAX_CANDIDATES:
                    break
        scored = []
        for zi in cands:
            _check_deadline(deadline)
            if zi.flag_bits & 0x1 or zi.file_size > MAX_MEMBER or zi.compress_size > MAX_MEMBER:
                continue
            try:
                with zf.open(zi) as f:
                    w, h, cgbi = png_info(f.read(HEAD_BYTES))
            except (ThumbError, zipfile.BadZipFile, OSError, EOFError, zlib.error, ValueError):
                continue
            if w * h > MAX_PIXELS:
                continue
            scored.append((not (prefer_custom and not cgbi), -(w * h), -zi.file_size, zi))
        scored.sort(key=lambda t: t[:3])
        for *_, zi in scored[:3]:
            _check_deadline(deadline)
            try:
                return uncrush(_read(zf, zi, MAX_MEMBER), deadline)
            except ThumbError as e:
                if str(e) == "time limit":
                    raise
            except (zipfile.BadZipFile, OSError, EOFError, zlib.error, ValueError):
                continue
    return None


# ---- JPEG (Pillow, lazy) ----

def to_jpeg(png: bytes) -> bytes:
    """A JPEG of at most SIDE x SIDE pixels and MAX_JPEG bytes. Needs Pillow."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    with Image.open(io.BytesIO(png), formats=["PNG"]) as im:
        if im.width * im.height > MAX_PIXELS:
            raise ThumbError("too many pixels")
        if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, (255, 255, 255))
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = im.convert("RGB")
        rgb.thumbnail((SIDE, SIDE))
        for q in QUALITIES:
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=q, optimize=True)
            if buf.tell() <= MAX_JPEG:
                return buf.getvalue()
    raise ThumbError("too big")


def thumb_bytes(ipa_path: str, prefer_custom: bool = False,
                deadline: Optional[float] = None) -> Optional[bytes]:
    png = icon_png(ipa_path, prefer_custom, deadline)
    if png is None:
        return None
    _check_deadline(deadline)
    return to_jpeg(png)


def make_thumb(ipa_path: str, dest: str, prefer_custom: bool = False,
               limit: float = TIME_LIMIT) -> tuple[bool, str]:
    """Write dest (a JPEG) from the .ipa's icon within `limit` seconds. Never raises.

    Returns (made, why); why is a fixed short word or an exception type name (no paths, no names).
    The work runs in a daemon thread; once the limit passes the result is dropped, and the thread
    stops at its next deadline check."""
    deadline = time.monotonic() + limit
    part = dest + ".part"
    lock = threading.Lock()
    state = {"abandoned": False, "made": False, "why": "timeout"}

    def work() -> None:
        why = "error"
        try:
            data = thumb_bytes(ipa_path, prefer_custom, deadline)
            if data is None:
                why = "no_icon"
                return
            with open(part, "wb") as f:
                f.write(data)
            with lock:
                if not state["abandoned"]:
                    os.replace(part, dest)
                    state["made"] = True
                    state["why"] = why = "ok"
        except ThumbError as e:
            why = "timeout" if str(e) == "time limit" else "unusable"
        except BaseException as e:  # noqa: BLE001 - never let it escape the thread
            why = type(e).__name__
        finally:
            with lock:
                if not state["abandoned"]:
                    state["why"] = why
            try:
                os.remove(part)
            except OSError:
                pass

    t = threading.Thread(target=work, name="thumb", daemon=True)
    try:
        t.start()
        t.join(max(0.0, limit))
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__
    with lock:
        if t.is_alive() and not state["made"]:
            state["abandoned"] = True
            return False, "timeout"
        return bool(state["made"]), str(state["why"])
