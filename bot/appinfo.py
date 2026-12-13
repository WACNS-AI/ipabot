"""Bounded, read-only peek at an .ipa's Info.plist for the app card.

Stdlib only. Never extracts to disk and never reads the main binary: the only
member opened is Payload/<X>.app/Info.plist, after the archive's end record has
been vetted so zipfile never indexes a hostile central directory.

The pre-flight check (A1) looks at member names only: known injected items
already in the app (as fixed labels, never a string from the zip) and the count
of loose .dylib files in the .app or its Frameworks/ folder.
"""
import os
import re
import struct
import unicodedata
import zipfile

from common.plistcheck import load_plist_dict

MIB = 1024 * 1024
MAX_PLIST = MIB
MAX_CD_SIZE = 32 * MIB
MAX_VALUE_LEN = 64

_EOCD_SIG = b"PK\x05\x06"
_EOCD_LEN = 22
_EOCD_TAIL = _EOCD_LEN + 0xFFFF  # 65557: record plus the longest comment
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_LOCATOR_LEN = 20
_EOCD_STRUCT = struct.Struct("<4s4H2LH")

_INFO_RE = re.compile(r"^(Payload/[^/]+\.app/)Info\.plist$")
# Path components (lowercase) of items a patched app already carries -> the label the card shows.
KNOWN_ITEMS = {
    "igamegod.framework": "iGameGod",
    "igamegodloader.dylib": "iGameGod",
    "cydiasubstrate.framework": "CydiaSubstrate",
    "libsubstrate.dylib": "CydiaSubstrate",
    "ellekit.framework": "ElleKit",
    "libellekit.dylib": "ElleKit",
    "orion.framework": "Orion",
    "cephei.framework": "Cephei",
}
_KNOWN_ORDER = ("iGameGod", "CydiaSubstrate", "ElleKit", "Orion", "Cephei")

_BIDI = frozenset(
    ["‎", "‏"]
    + [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
)


def _eocd_ok(path, max_entries):
    """True if the end record looks like a plain, small, single-disk zip."""
    size = os.path.getsize(path)
    if size < _EOCD_LEN:
        return False
    # Read 20 extra bytes so a zip64 locator before a max-length comment is seen.
    want = min(size, _EOCD_TAIL + _ZIP64_LOCATOR_LEN)
    with open(path, "rb") as f:
        f.seek(size - want)
        tail = f.read(want)
    if len(tail) != want:
        return False
    search_from = max(0, len(tail) - _EOCD_TAIL)
    # Same choice zipfile makes: the last signature in the tail.
    pos = tail.rfind(_EOCD_SIG, search_from)
    if pos < 0 or pos + _EOCD_LEN > len(tail):
        return False
    (_sig, disk, cd_disk, n_disk, n_total, cd_size, cd_offset,
     _comment_len) = _EOCD_STRUCT.unpack_from(tail, pos)
    if n_disk == 0xFFFF or n_total == 0xFFFF:
        return False
    if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        return False
    loc = pos - _ZIP64_LOCATOR_LEN
    if loc >= 0 and tail[loc:loc + 4] == _ZIP64_LOCATOR_SIG:
        return False
    if loc < 0 and size > len(tail):
        return False  # cannot see where a locator would be; be safe
    if disk != 0 or cd_disk != 0 or n_disk != n_total:
        return False
    if n_total > max_entries:
        return False
    if cd_size > MAX_CD_SIZE:
        return False
    # The central directory must end right where the end record starts: no
    # prepended data and no gap, so zipfile reads exactly the bytes counted below.
    eocd_at = size - len(tail) + pos
    if cd_offset + cd_size != eocd_at:
        return False
    # zipfile ignores the claimed entry count and parses records until it has
    # read cd_size bytes, so count the real records the same way first.
    return _count_records(path, cd_offset, cd_size, max_entries) == n_total


_CD_SIG = b"PK\x01\x02"
_CD_HEAD = 46  # fixed part of a central directory record


def _count_records(path, cd_offset, cd_size, max_entries):
    """Number of central directory records, walked like zipfile does; -1 if bad or too many."""
    with open(path, "rb") as f:
        f.seek(cd_offset)
        cd = f.read(cd_size)
    if len(cd) != cd_size:
        return -1
    view = memoryview(cd)
    at = count = 0
    while at < cd_size:
        if count >= max_entries or at + _CD_HEAD > cd_size or view[at:at + 4] != _CD_SIG:
            return -1
        n, m, k = struct.unpack_from("<3H", cd, at + 28)
        at += _CD_HEAD + n + m + k
        count += 1
    return count if at == cd_size else -1


def _clean(value):
    if not isinstance(value, str):
        return None
    out = "".join(
        ch for ch in value
        if ch not in _BIDI and unicodedata.category(ch) not in ("Cc", "Cf")
    )
    out = out[:MAX_VALUE_LEN]
    return out or None


def _read_info(path, max_entries):
    if not _eocd_ok(path, max_entries):
        return None
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        hits = [(i, m.group(1)) for i in infos for m in [_INFO_RE.match(i.filename)] if m]
        if len(hits) != 1:
            return None
        info, prefix = hits[0]
        if info.flag_bits & 1:
            return None
        if info.file_size > MAX_PLIST or info.compress_size > MAX_PLIST:
            return None
        with zf.open(info) as fh:
            data = fh.read(MAX_PLIST + 1)
        if len(data) > MAX_PLIST:
            return None
        plugins = prefix + "PlugIns/"
        watch = prefix + "Watch/"
        exts = set()
        has_watch = False
        known = set()
        loose = 0
        for i in infos:
            name = i.filename
            if name.startswith(prefix):
                hit, is_loose = _scan_member(name[len(prefix):])
                if hit is not None:
                    known.add(hit)
                loose += is_loose
            if name.startswith(plugins):
                first = name[len(plugins):].split("/", 1)
                if len(first) == 2 and first[0].endswith(".appex") and len(first[0]) > 6:
                    exts.add(first[0])
            elif name.startswith(watch):
                has_watch = True
    try:
        plist = load_plist_dict(data, max_bytes=MAX_PLIST, max_keys=4096, max_depth=32)
    except Exception:
        return None
    if not isinstance(plist, dict):
        return None
    name = _clean(plist.get("CFBundleDisplayName")) or _clean(plist.get("CFBundleName"))
    return {
        "name": name,
        "bundle_id": _clean(plist.get("CFBundleIdentifier")),
        "version": _clean(plist.get("CFBundleShortVersionString")),
        "build": _clean(plist.get("CFBundleVersion")),
        "min_os": _clean(plist.get("MinimumOSVersion")),
        "n_ext": len(exts),
        "has_watch": has_watch,
        "known": [k for k in _KNOWN_ORDER if k in known],
        "loose_dylibs": loose,
    }


def _scan_member(rel):
    """(known label or None, 1 if a loose .dylib else 0) for a member path inside the .app.

    Loose: a .dylib right in the .app or in its Frameworks/ folder, not a known item and not
    Apple's Swift runtime (libswift*.dylib, which older apps ship in Frameworks/).
    """
    if not rel or rel.endswith("/"):
        parts = [p for p in rel.split("/") if p]
        is_dir = True
    else:
        parts = rel.split("/")
        is_dir = False
    label = None
    for p in parts:
        label = KNOWN_ITEMS.get(p.lower())
        if label is not None:
            break
    if is_dir or label is not None:
        return label, 0
    low = parts[-1].lower()
    if (low.endswith(".dylib") and len(low) > 6 and not low.startswith("libswift")
            and (len(parts) == 1 or (len(parts) == 2 and parts[0] == "Frameworks"))):
        return None, 1
    return None, 0


def read_info(path, max_entries):
    """Return the app card fields for the .ipa at path, or None.

    Fields: name, bundle_id, version, build, min_os, n_ext, has_watch, known (labels of
    injected items already in the app, e.g. ['iGameGod', 'CydiaSubstrate']) and loose_dylibs.

    Any problem at all (not a zip, zip64, too many entries, no or several
    Info.plist, oversized or encrypted entry, bad plist) gives None.
    """
    try:
        return _read_info(path, max_entries)
    except Exception:
        return None
