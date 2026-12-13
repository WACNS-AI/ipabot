"""Checks on the patched .ipa, after cyan succeeded and before the job is marked DONE.

Read-only and bounded: the output .ipa is opened as a zip, at most MAX_MACHO Mach-O files are
looked at, at most READ_LIMIT bytes of each are read (headers and load commands only), and the
whole check stops after TIME_LIMIT seconds. It never raises and never fails a job: it only returns
warnings for the user to look at.

Each warning is a dict {"code": str, "name": str, "detail": str}:

    code          name                                   detail
    missing_dep   the binary (bundle-relative path)      the dependency as written (@rpath/...)
    missing_weak  the binary                             the weak dependency as written
    encrypted     the binary                             ""
    no_arm64      the binary                             ""
    jb_path       the binary (not the main executable)   the absolute jailbreak path it loads
    arm64e        the binary                             "" (arm64 + arm64e, Thin off), or ARM64E_ONLY
                                                         (no arm64 slice: Thin can't fix it)
    dup           the item cyan replaced                 ""

Names come from the user's files, so they are untrusted: control and bidi characters are dropped
and each value is clipped to MAX_TEXT characters. The UI must still escape them. Nothing here logs.
"""

from __future__ import annotations

import posixpath
import re
import struct
import time
import unicodedata
import zipfile
from typing import Callable, Iterable, Optional

from common import plistcheck

MB = 1024 * 1024

# Warning codes, most severe first: the list is sorted in this order before it is capped.
MISSING_DEP = "missing_dep"
ENCRYPTED = "encrypted"
NO_ARM64 = "no_arm64"
JB_PATH = "jb_path"
ARM64E = "arm64e"
DUP = "dup"
MISSING_WEAK = "missing_weak"
CODES = (MISSING_DEP, ENCRYPTED, NO_ARM64, JB_PATH, ARM64E, DUP, MISSING_WEAK)

# detail of an arm64e warning for a binary with no plain arm64 slice: cyan's Thin (lipo -thin arm64)
# fails quietly on it, so it is flagged whatever the Thin option says.
ARM64E_ONLY = "no arm64 build"

MAX_WARNINGS = 20
MAX_MACHO = 300  # Mach-O files parsed
MAX_PROBES = 3000  # candidate members opened to look at their magic
READ_LIMIT = 2 * MB  # bytes read from the start of each Mach-O (and of a fat slice past them)
MAX_SLICE_OFFSET = 1024 * MB  # a fat slice starting further in is not re-read
TIME_LIMIT = 20.0
MAX_TEXT = 60
MAX_INFO_PLIST = 1 * MB
MAX_FAT_ARCHS = 16
MAX_NCMDS = 4096

# Mach-O constants
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF
MH_MAGIC = 0xFEEDFACE
MH_MAGIC_64 = 0xFEEDFACF
CPU_ARCH_ABI64 = 0x01000000
CPU_TYPE_ARM = 12
CPU_TYPE_ARM64 = CPU_TYPE_ARM | CPU_ARCH_ABI64
CPU_SUBTYPE_MASK = 0xFF000000
CPU_SUBTYPE_ARM64E = 2

LC_REQ_DYLD = 0x80000000
LC_LOAD_DYLIB = 0xC
LC_LOAD_WEAK_DYLIB = 0x18 | LC_REQ_DYLD
LC_REEXPORT_DYLIB = 0x1F | LC_REQ_DYLD
LC_LAZY_LOAD_DYLIB = 0x20
LC_LOAD_UPWARD_DYLIB = 0x23 | LC_REQ_DYLD
LC_RPATH = 0x1C | LC_REQ_DYLD
LC_ENCRYPTION_INFO = 0x21
LC_ENCRYPTION_INFO_64 = 0x2C
_DYLIB_CMDS = (LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_REEXPORT_DYLIB, LC_LAZY_LOAD_DYLIB,
               LC_LOAD_UPWARD_DYLIB)

# Absolute load paths under these prefixes come from a jailbreak, unless they are system libraries.
JB_PREFIXES = ("/Library/", "/var/jb/", "/usr/lib/")
# System libraries under /usr/lib/ (matched on the part after /usr/lib/, lower case). Generous on
# purpose: a false jb_path warning is worse than a missed one.
SYSTEM_USR_LIB = (
    "swift/", "system/", "libsystem", "libc++", "libc.", "libobjc", "libz.", "libz.1", "libsqlite3",
    "libiconv", "libxml2", "libxslt", "libexslt", "libresolv", "libbz2", "liblzma", "libcompression",
    "libcharset", "libicucore", "libstdc++", "libarchive", "libbsm", "libcache", "libcommoncrypto",
    "libcorecrypto", "libdispatch", "libdl.", "libm.", "libpthread", "libinfo", "libmobilegestalt",
    "libnetwork", "libpcap", "libedit", "libncurses", "libform", "libmenu", "libpanel", "libtidy",
    "libutil", "libmecab", "libchinesetokenizer", "libcmph", "libenergytrace", "libapple_nghttp2",
    "libboringssl", "libcoretls", "libsandbox", "liblangid", "libheimdal", "libprequelite",
    "libaccessibility", "libcrfsuite", "libmis", "libate", "libktrace", "libgcc", "libunwind",
    "libxpc", "liblaunch", "libextension", "libmatch", "libspindump", "libperfcheck",
    "libnfshared", "libquit", "libauto", "libdyld", "libmacho", "libremovefile", "libcopyfile",
    "libkeymgr", "libsystem_", "libswift", "libamsupport", "libmrc", "libdns_services",
    "libcoreentitlements", "libtrustcache", "libfakelink", "libbootpolicy", "libapplearchive",
    "libnetworkextension", "libtailspin", "libsysdiagnose", "libmecabra", "libgermantok",
    "libipconfig", "libpmenergy", "libpmsample", "libtelephonyutil", "libcupolicy", "liblockdown",
    "libmobilegestaltextensions", "libsmc", "libafc", "libparallelcompression", "libmarisa",
    "libtextencoding", "libcoreroutine", "libobjc-trampolines", "libffi", "libblas", "liblapack",
    "libcblas", "libcurl", "libssl", "libcrypto", "libexpat", "libpam", "libxar", "libbsdxml",
)

_DROP_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")  # control, format (bidi), unassigned
_DUP_RE = re.compile(r"^\[\?\] (.+) already existed, replacing$")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_APP_RE = re.compile(r"^(Payload/[^/]+\.app/)Info\.plist$")
_RELATIVE = ("@rpath/", "@executable_path/", "@loader_path/")
_FRAMEWORK_BIN = re.compile(r"(?:^|/)([^/]+)\.framework/\1$")


class _TimeUp(Exception):
    pass


def clip(text, keep_tail: bool = False) -> str:
    """A display-safe string: control, format (bidi) and unassigned characters dropped, whitespace
    collapsed, at most MAX_TEXT characters (paths keep their tail, after an ellipsis)."""
    if not isinstance(text, str):
        return ""
    text = "".join(" " if c.isspace() else c for c in text
                   if c.isspace() or unicodedata.category(c) not in _DROP_CATEGORIES)
    text = " ".join(text.split())
    if len(text) > MAX_TEXT:
        text = ("…" + text[-(MAX_TEXT - 1):]) if keep_tail else text[:MAX_TEXT]
    return text


def dup_item(line) -> Optional[str]:
    """For cyan's "[?] X already existed, replacing" line, the cleaned base name of X ("" when
    nothing is left); None for any other line."""
    if not isinstance(line, str):
        return None
    m = _DUP_RE.match(_ANSI.sub("", line).strip())
    if not m:
        return None
    name = m.group(1).strip().strip("\"'").strip()
    return clip(name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip())


def dup_items(lines: Iterable) -> list[str]:
    """dup_item() of every matching line, in order, without repeats, at most MAX_WARNINGS."""
    out: list[str] = []
    for line in lines or ():
        name = dup_item(line)
        if name and name not in out:
            out.append(name)
            if len(out) >= MAX_WARNINGS:
                break
    return out


# ---- Mach-O parsing ----

class Slice:
    """One architecture of a Mach-O file. `parsed` is False when its header lies past the bytes
    read (then only cputype/cpusubtype, from the fat table, are known)."""

    def __init__(self, cputype: int, cpusubtype: int, offset: int = 0, size: int = 0):
        self.cputype = cputype
        self.cpusubtype = cpusubtype
        self.offset = offset  # where the slice starts in the file, and its size (fat table)
        self.size = size
        self.parsed = False
        self.deps: list[tuple[str, bool]] = []  # (install name, weak)
        self.rpaths: list[str] = []
        self.cryptid = 0

    @property
    def arch(self) -> str:
        sub = self.cpusubtype & ~CPU_SUBTYPE_MASK & 0xFFFFFFFF
        if self.cputype == CPU_TYPE_ARM64:
            return "arm64e" if sub == CPU_SUBTYPE_ARM64E else "arm64"
        if self.cputype == CPU_TYPE_ARM:
            return "arm"
        return "other"


def _cstr(data: bytes, start: int, end: int) -> str:
    if start < 0 or start >= end or end > len(data):
        return ""
    raw = data[start:end]
    nul = raw.find(b"\0")
    if nul >= 0:
        raw = raw[:nul]
    return raw.decode("utf-8", "replace")


def _parse_thin(data: bytes, base: int, sl: Slice) -> None:
    """Fill sl from a thin 64-bit Mach-O header at data[base:]. Bounded; never raises on bad input."""
    if base < 0 or base + 32 > len(data):
        return
    magic, cputype, cpusubtype, _ftype, ncmds, sizeofcmds = struct.unpack_from("<6I", data, base)
    if magic != MH_MAGIC_64:
        return
    sl.cputype, sl.cpusubtype = cputype, cpusubtype
    sl.parsed = True
    off = base + 32
    end = min(len(data), off + sizeofcmds)
    for _ in range(min(ncmds, MAX_NCMDS)):
        if off + 8 > end:
            break
        cmd, cmdsize = struct.unpack_from("<2I", data, off)
        if cmdsize < 8 or off + cmdsize > end:
            break
        stop = off + cmdsize
        if cmd in _DYLIB_CMDS and cmdsize >= 24:
            name = _cstr(data, off + struct.unpack_from("<I", data, off + 8)[0], stop)
            if name:
                sl.deps.append((name, cmd == LC_LOAD_WEAK_DYLIB))
        elif cmd == LC_RPATH and cmdsize >= 12:
            path = _cstr(data, off + struct.unpack_from("<I", data, off + 8)[0], stop)
            if path:
                sl.rpaths.append(path)
        elif cmd in (LC_ENCRYPTION_INFO, LC_ENCRYPTION_INFO_64) and cmdsize >= 20:
            sl.cryptid = struct.unpack_from("<I", data, off + 16)[0]
        off = stop


def parse_macho(data: bytes) -> Optional[list[Slice]]:
    """The slices of a (thin or fat) Mach-O from its first bytes, or None when it is not one.

    Load commands are read for 64-bit slices whose header lies within `data`; for the others only
    the architecture is known. Never raises."""
    try:
        return _parse_macho(bytes(data))
    except Exception:  # noqa: BLE001 - malformed input must never escape
        return None


def _parse_macho(data: bytes) -> Optional[list[Slice]]:
    if len(data) < 8:
        return None
    be = struct.unpack_from(">I", data, 0)[0]
    le = struct.unpack_from("<I", data, 0)[0]
    if be in (FAT_MAGIC, FAT_MAGIC_64):
        nfat = struct.unpack_from(">I", data, 4)[0]
        if nfat == 0 or nfat > MAX_FAT_ARCHS:
            return None  # e.g. a Java class file (same magic)
        is64 = be == FAT_MAGIC_64
        step = 32 if is64 else 20
        if 8 + nfat * step > len(data):
            return None
        slices = []
        for i in range(nfat):
            pos = 8 + i * step
            if is64:
                cputype, cpusubtype, offset, size = struct.unpack_from(">IIQQ", data, pos)
            else:
                cputype, cpusubtype, offset, size = struct.unpack_from(">IIII", data, pos)
            if size == 0 or offset < 8 + nfat * step:
                return None
            sl = Slice(cputype, cpusubtype, offset, size)
            if offset + 32 <= len(data):
                _parse_thin(data, offset, sl)
                if sl.parsed and (sl.cputype, sl.cpusubtype) != (cputype, cpusubtype):
                    sl = Slice(cputype, cpusubtype, offset, size)  # header disagrees: arch only
            slices.append(sl)
        return slices
    if le == MH_MAGIC_64:
        sl = Slice(0, 0, 0, len(data))
        _parse_thin(data, 0, sl)
        return [sl] if sl.parsed else None
    if le == MH_MAGIC:
        if len(data) < 28:
            return None
        cputype, cpusubtype = struct.unpack_from("<2I", data, 4)
        return [Slice(cputype, cpusubtype, 0, len(data))]
    return None


def main_slice(slices: list[Slice]) -> Optional[Slice]:
    """The slice whose load commands are checked: arm64, else arm64e, else any parsed one."""
    parsed = [s for s in slices if s.parsed]
    for arch in ("arm64", "arm64e"):
        for s in parsed:
            if s.arch == arch:
                return s
    return parsed[0] if parsed else None


# ---- the bundle ----

def is_system_path(path: str) -> bool:
    """True for an absolute load path that is a system library (never a jb_path warning)."""
    if not path.startswith(JB_PREFIXES):
        return True
    if path.startswith("/usr/lib/"):
        rest = path[len("/usr/lib/"):].lower()
        return rest.startswith(SYSTEM_USR_LIB)
    return False


def _swift_runtime(dep: str) -> bool:
    base = dep.rsplit("/", 1)[-1].lower()
    return base.startswith("libswift") and base.endswith(".dylib")


def _expand(path: str, exe_dir: str, loader_dir: str) -> Optional[str]:
    """A bundle path for @executable_path/@loader_path paths, None for anything else."""
    for token, base in (("@executable_path", exe_dir), ("@loader_path", loader_dir)):
        if path == token or path.startswith(token + "/"):
            return posixpath.normpath(base + path[len(token):])
    return None


def resolves(dep: str, binary: str, rpaths: list[tuple[str, str]], exe_dir: str,
             files: set) -> bool:
    """Whether a relative dependency (@rpath/@executable_path/@loader_path) of `binary` (a zip
    member name) is a file in the bundle. `rpaths` holds (rpath, directory of the binary that
    declared it) pairs, the binary's own first, then the main executable's."""
    loader_dir = posixpath.dirname(binary)
    if dep.startswith("@rpath/"):
        rest = dep[len("@rpath"):]
        for rp, owner_dir in rpaths:
            if rp.startswith("/"):
                continue  # outside the bundle (e.g. /usr/lib/swift)
            base = _expand(rp, exe_dir, owner_dir)
            if base is not None and posixpath.normpath(base + rest) in files:
                return True
        return _swift_runtime(dep)  # the Swift runtime ships with iOS
    target = _expand(dep, exe_dir, loader_dir)
    return target is not None and target in files


class _Scan:
    def __init__(self, deadline: float, clock: Callable[[], float]):
        self.deadline = deadline
        self.clock = clock
        self.warnings: list[dict] = []
        self.keys: set = set()
        self.per_code: dict = {}
        self.complete = True

    def tick(self) -> None:
        if self.clock() > self.deadline:
            raise _TimeUp()

    def add(self, code: str, name: str, detail: str = "") -> None:
        w = {"code": code, "name": clip(name, keep_tail=True), "detail": clip(detail, keep_tail=True)}
        key = (w["code"], w["name"], w["detail"])
        # At most MAX_WARNINGS per code, so many minor ones can't crowd out a severe one.
        if key not in self.keys and self.per_code.get(code, 0) < MAX_WARNINGS:
            self.keys.add(key)
            self.per_code[code] = self.per_code.get(code, 0) + 1
            self.warnings.append(w)


def _read(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, limit: int) -> bytes:
    if zi.flag_bits & 0x1:
        return b""  # encrypted zip member
    with zf.open(zi) as f:
        return f.read(limit)


def _read_at(zf: zipfile.ZipFile, zi: zipfile.ZipInfo, offset: int, limit: int) -> bytes:
    """At most `limit` bytes of a member from `offset` on (ZipExtFile.seek: a compressed member is
    decompressed up to there, so the caller keeps this behind the time box)."""
    if zi.flag_bits & 0x1 or offset < 0 or offset >= zi.file_size:
        return b""
    with zf.open(zi) as f:
        f.seek(offset)
        return f.read(limit)


def _late_slice(st: "_Scan", zf: zipfile.ZipFile, zi: zipfile.ZipInfo,
                slices: list[Slice]) -> Optional[Slice]:
    """For a fat file whose arm64 (else arm64e) slice header lies past the bytes first read: that
    slice parsed from its own offset, put in its place in `slices`. None when there is none or it
    can't be read or parsed."""
    late = None
    for arch in ("arm64", "arm64e"):
        late = next((s for s in slices if not s.parsed and s.arch == arch), None)
        if late is not None:
            break
    if late is None or late.offset > MAX_SLICE_OFFSET:
        return None
    st.tick()
    try:
        data = _read_at(zf, zi, late.offset, min(late.size, READ_LIMIT))
    except Exception:  # noqa: BLE001 - unreadable: the caller treats it as unknown
        return None
    st.tick()
    sl = Slice(late.cputype, late.cpusubtype, late.offset, late.size)
    try:
        _parse_thin(data, 0, sl)
    except Exception:  # noqa: BLE001
        return None
    if not sl.parsed or (sl.cputype, sl.cpusubtype) != (late.cputype, late.cpusubtype):
        return None
    slices[slices.index(late)] = sl
    return sl


def _app_root(zf: zipfile.ZipFile) -> tuple[Optional[str], Optional[zipfile.ZipInfo]]:
    for zi in zf.infolist():
        m = _APP_RE.match(zi.filename)
        if m:
            return m.group(1), zi
    return None, None


def _executable(zf: zipfile.ZipFile, info: Optional[zipfile.ZipInfo], prefix: str) -> str:
    name = ""
    if info is not None and info.file_size <= MAX_INFO_PLIST:
        try:
            plist = plistcheck.load_plist_dict(_read(zf, info, MAX_INFO_PLIST + 1),
                                               max_bytes=MAX_INFO_PLIST, max_keys=4096, max_depth=32)
            value = plist.get("CFBundleExecutable")
            if isinstance(value, str):
                name = value
        except Exception:  # noqa: BLE001 - a bad Info.plist just means "use the folder name"
            name = ""
    if not name or "/" in name or name in (".", ".."):
        name = prefix[len("Payload/"):-len(".app/")]
    return name


def _candidate(rel: str) -> Optional[str]:
    """'main' is decided by the caller; this says 'loose' or 'framework' or None for rel (a path
    relative to the .app folder)."""
    if not rel or rel.endswith("/") or "_CodeSignature/" in rel:
        return None
    if "/" not in rel:
        return "loose" if rel.lower().endswith(".dylib") else None
    if not rel.startswith("Frameworks/"):
        return None
    base = rel.rsplit("/", 1)[-1]
    if rel.lower().endswith(".dylib") or _FRAMEWORK_BIN.search(rel) or "." not in base:
        return "framework"
    return None


def scan(ipa_path: str, thin: bool = False, replaced: Iterable[str] = (),
         time_limit: float = TIME_LIMIT, clock: Callable[[], float] = time.monotonic,
         max_macho: int = MAX_MACHO) -> tuple[list[dict], bool]:
    """(warnings, complete): the checks on the patched .ipa. `thin` is the job's Thin option;
    `replaced` holds the names cyan said it replaced (dup_items() of its output). complete is False
    when a limit (time, file count) cut the check short or the .ipa could not be read. Never
    raises."""
    st = _Scan(clock() + max(0.0, time_limit), clock)
    for name in list(replaced or ())[:MAX_WARNINGS]:
        if isinstance(name, str):
            name = clip(name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])
            if name:
                st.add(DUP, name)
    try:
        _scan_ipa(st, ipa_path, bool(thin), max_macho)
    except _TimeUp:
        st.complete = False
    except Exception:  # noqa: BLE001 - never fail a job over a check
        st.complete = False
    order = {c: i for i, c in enumerate(CODES)}
    warnings = sorted(st.warnings, key=lambda w: order.get(w["code"], len(CODES)))
    return warnings[:MAX_WARNINGS], st.complete


def check(ipa_path: str, thin: bool = False, replaced: Iterable[str] = (),
          time_limit: float = TIME_LIMIT) -> list[dict]:
    """scan() without the completeness flag. Never raises."""
    try:
        return scan(ipa_path, thin, replaced, time_limit)[0]
    except Exception:  # noqa: BLE001
        return []


def _scan_ipa(st: _Scan, ipa_path: str, thin: bool, max_macho: int) -> None:
    with zipfile.ZipFile(ipa_path) as zf:
        st.tick()
        prefix, info = _app_root(zf)
        if prefix is None:
            st.complete = False
            return
        exe = _executable(zf, info, prefix)
        exe_dir = prefix.rstrip("/")
        main_name = prefix + exe
        files = {posixpath.normpath(zi.filename) for zi in zf.infolist()
                 if not zi.filename.endswith("/")}
        members = []
        main_info = None
        for zi in zf.infolist():
            if not zi.filename.startswith(prefix):
                continue
            if zi.filename == main_name:
                main_info = zi
                continue
            kind = _candidate(zi.filename[len(prefix):])
            if kind:
                members.append((kind, zi))
        members.sort(key=lambda t: t[1].filename)
        if main_info is not None:
            members.insert(0, ("main", main_info))
        st.tick()

        binaries: list[tuple[str, str, list[Slice], Optional[Slice]]] = []
        probes = 0
        for kind, zi in members:
            st.tick()
            if len(binaries) >= max_macho or probes >= MAX_PROBES:
                st.complete = False
                break
            probes += 1
            try:
                data = _read(zf, zi, READ_LIMIT)
            except Exception:  # noqa: BLE001 - unreadable member: skip it
                continue
            slices = parse_macho(data)
            if not slices:
                continue
            ms = main_slice(slices)
            if ms is None or ms.arch not in ("arm64", "arm64e"):
                ms = _late_slice(st, zf, zi, slices) or ms
            binaries.append((kind, zi.filename, slices, ms))

        # None: the main executable is there but its load commands could not be read, so whether
        # an @rpath dependency of another binary resolves through its rpaths is unknown.
        main_rpaths: Optional[list[tuple[str, str]]] = []
        for kind, name, _slices, ms in binaries:
            if kind == "main":
                if ms is None:
                    main_rpaths = None
                    st.complete = False
                else:
                    main_rpaths = [(rp, exe_dir) for rp in ms.rpaths]

        for kind, name, slices, ms in binaries:
            st.tick()
            rel = name[len(prefix):]
            if kind != "main":
                # What is in the output counts, not the Thin option: cyan's thinning skips (and
                # only counts) a binary with no arm64 slice, so an arm64e-only one stays as is.
                archs = {s.arch for s in slices}
                if not archs & {"arm64", "arm64e"}:
                    st.add(NO_ARM64, rel)
                elif "arm64" not in archs:
                    st.add(ARM64E, rel, ARM64E_ONLY)
                elif "arm64e" in archs and not thin:
                    st.add(ARM64E, rel)
                if any(s.parsed and s.cryptid for s in slices):
                    st.add(ENCRYPTED, rel)
            if ms is None:
                continue
            own_dir = posixpath.dirname(name)
            rpaths = [(rp, own_dir) for rp in ms.rpaths]
            if kind != "main" and main_rpaths:
                rpaths += main_rpaths
            for dep, weak in ms.deps:
                if dep.startswith("/"):
                    if kind != "main" and not is_system_path(dep):
                        st.add(JB_PATH, rel, dep)
                    continue
                if not dep.startswith(_RELATIVE):
                    continue
                if main_rpaths is None and kind != "main" and dep.startswith("@rpath/"):
                    continue  # unknown (see main_rpaths)
                if not resolves(dep, name, rpaths, exe_dir, files):
                    st.add(MISSING_WEAK if weak else MISSING_DEP, rel, dep)
