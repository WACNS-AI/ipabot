"""Checks on untrusted archives before the patching tool sees them.

cyan v1.4.4 unpacks the .ipa with `unzip` (or zipfile.extractall), .deb files
with `ar` + `tar`, and .cyan files with zipfile. Those already drop `..` and
absolute paths, but nothing limits the unpacked size, symlinks are kept, and a
.cyan file's config.json is copied straight into cyan's arguments (so it could
set the output path). These checks close those gaps. The worker also watches
the job folder's size while cyan runs, as a backstop for archives that lie
about their sizes.
"""

from __future__ import annotations

import json
import os
import posixpath
import stat
import zipfile
from dataclasses import dataclass

from common import options as opt
from common import plistcheck


class UnsafeInput(Exception):
    """Raised with a message that is safe to show to the user."""


@dataclass
class ZipReport:
    entries: int
    unpacked: int


def _entry_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return info.create_system == 3 and stat.S_ISLNK(mode)


def _check_name(name: str) -> None:
    if not name or "\x00" in name:
        raise UnsafeInput("archive has an empty or invalid entry name")
    if name.startswith("/") or name.startswith("\\") or (len(name) > 1 and name[1] == ":"):
        raise UnsafeInput(f"archive entry has an absolute path: {name[:80]}")
    parts = name.replace("\\", "/").split("/")
    if ".." in parts:
        raise UnsafeInput(f"archive entry escapes its folder: {name[:80]}")


def _check_symlink(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> None:
    if info.file_size > 1024:
        raise UnsafeInput(f"symlink target too long: {info.filename[:80]}")
    target = zf.read(info).decode("utf-8", "replace")
    if not target or target.startswith("/") or "\x00" in target:
        raise UnsafeInput(f"symlink points outside the archive: {info.filename[:80]}")
    base = posixpath.dirname(info.filename.rstrip("/"))
    resolved = posixpath.normpath(posixpath.join(base, target))
    if resolved == ".." or resolved.startswith("../"):
        raise UnsafeInput(f"symlink points outside the archive: {info.filename[:80]}")


def inspect_zip(path: str, max_unpacked: int, max_entries: int,
                allow_symlinks: bool = True) -> ZipReport:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise UnsafeInput(f"{os.path.basename(path)} is not a valid zip archive")
    with zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise UnsafeInput(f"archive has too many entries ({len(infos)} > {max_entries})")
        total = 0
        for info in infos:
            _check_name(info.filename)
            if info.flag_bits & 0x1:
                raise UnsafeInput("encrypted zip entries are not supported")
            total += info.file_size
            if total > max_unpacked:
                raise UnsafeInput(
                    f"archive unpacks to more than {max_unpacked // (1024 * 1024)} MB")
            if _entry_is_symlink(info):
                if not allow_symlinks:
                    raise UnsafeInput(f"symlinks are not allowed here: {info.filename[:80]}")
                _check_symlink(zf, info)
        return ZipReport(entries=len(infos), unpacked=total)


def check_ipa(path: str, max_unpacked: int, max_entries: int) -> ZipReport:
    report = inspect_zip(path, max_unpacked, max_entries, allow_symlinks=True)
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
    if not any(n.startswith("Payload/") for n in names):
        raise UnsafeInput("not an .ipa: there is no Payload folder")
    apps = {n.split("/")[1] for n in names if n.startswith("Payload/") and n.count("/") >= 2}
    apps = {a for a in apps if a.endswith(".app")}
    if len(apps) != 1:
        raise UnsafeInput("the .ipa must contain exactly one .app")
    if not any(n.endswith(".app/Info.plist") for n in names):
        raise UnsafeInput("not an .ipa: the app has no Info.plist")
    return report


BUNDLE_SUFFIXES = (".framework", ".appex", ".bundle", ".dylib")


def extract_bundle_zip(path: str, dest: str, max_unpacked: int, max_entries: int) -> list[str]:
    """Unpack a .zip holding .framework/.appex/.bundle folders (or .dylib files).

    Returns the paths of the top-level items to inject. Symlinks are refused,
    and the bytes actually written are counted, so a lying archive still stops.
    """
    inspect_zip(path, max_unpacked, max_entries, allow_symlinks=False)
    os.makedirs(dest, exist_ok=True)
    dest_real = os.path.realpath(dest)
    written = 0
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("__MACOSX/") or posixpath.basename(name.rstrip("/")) == ".DS_Store":
                continue
            target = os.path.realpath(os.path.join(dest, *name.rstrip("/").split("/")))
            if not (target == dest_real or target.startswith(dest_real + os.sep)):
                raise UnsafeInput(f"archive entry escapes its folder: {name[:80]}")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_unpacked:
                        raise UnsafeInput("archive unpacks to more than allowed")
                    out.write(chunk)
    items = []
    for entry in sorted(os.listdir(dest)):
        if entry.endswith(BUNDLE_SUFFIXES):
            items.append(os.path.join(dest, entry))
    if not items:
        raise UnsafeInput(
            f"{os.path.basename(path)} has no .framework, .appex, .bundle or .dylib at its top level")
    return items


def check_deb(path: str) -> None:
    with open(path, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise UnsafeInput(f"{os.path.basename(path)} is not a .deb package")


def check_macho(path: str) -> None:
    magics = {
        b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",  # fat
        b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",  # 32-bit
        b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",  # 64-bit
    }
    with open(path, "rb") as f:
        if f.read(4) not in magics:
            raise UnsafeInput(f"{os.path.basename(path)} is not a Mach-O dylib")


def check_plist(path: str) -> None:
    """Refuse a plist (merge plist or entitlements) that is too big, unsafe or not a dictionary."""
    with open(path, "rb") as f:
        data = f.read(plistcheck.MAX_PLIST_BYTES + 1)
    try:
        plistcheck.load_plist_dict(data)
    except plistcheck.PlistError as e:
        raise UnsafeInput(f"{os.path.basename(path)}: {e}")


# Keys cgen writes into config.json, and what each may hold. Anything else
# (for example "o", "output", "i", "cyan", "overwrite") is refused, because
# cyan copies these keys straight into its own arguments.
_CYAN_FILE_KEYS = {"f", "k", "l", "x"}          # must be true; the file is inside the .cyan
_CYAN_VALUE_KEYS = {"n": "name", "v": "version", "b": "bundle_id", "m": "min_os"}
_CYAN_TOGGLE_KEYS = set(opt.TOGGLES)
_CYAN_ALLOWED_ENTRIES = ("config.json", "icon.idk", "merge.plist", "new.entitlements")


def check_cyan_file(path: str, max_unpacked: int, max_entries: int) -> dict:
    inspect_zip(path, max_unpacked, max_entries, allow_symlinks=False)
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if not (name in _CYAN_ALLOWED_ENTRIES or name.startswith("inject/")):
                raise UnsafeInput(f".cyan file has an unexpected entry: {name[:80]}")
        try:
            info = zf.getinfo("config.json")
        except KeyError:
            raise UnsafeInput(".cyan file has no config.json")
        if info.file_size > 64 * 1024:
            raise UnsafeInput(".cyan config.json is too large")
        try:
            config = json.loads(zf.read(info))
        except ValueError:
            raise UnsafeInput(".cyan config.json is not valid JSON")
    if not isinstance(config, dict):
        raise UnsafeInput(".cyan config.json must be an object")
    for key, value in config.items():
        if key in _CYAN_FILE_KEYS:
            if value is not True:
                raise UnsafeInput(f".cyan option {key!r} must be true")
        elif key in _CYAN_TOGGLE_KEYS:
            if not isinstance(value, bool):
                raise UnsafeInput(f".cyan option {key!r} must be true or false")
        elif key in _CYAN_VALUE_KEYS:
            if opt.validate_value(_CYAN_VALUE_KEYS[key], value) is None:
                raise UnsafeInput(f".cyan option {key!r} has an invalid value")
        else:
            raise UnsafeInput(f".cyan option {key!r} is not allowed")
    return config
