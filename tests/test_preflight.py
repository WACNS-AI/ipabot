"""Tests for worker/preflight.py: the Mach-O parser on synthetic thin and fat binaries, dependency
resolution, each warning code, the limits and the time box. Stdlib only.

Keep this module's imports to the stdlib and worker/common: tests/e2e_worker.py imports the
builders below (thin_macho, fat_macho, thin_slice, add_dylib_load, ...).
"""

import os
import plistlib
import random
import struct
import tempfile
import unittest
import zipfile

from worker import preflight as pf

# ---- building synthetic Mach-O files ----

ARM64 = pf.CPU_TYPE_ARM64
ARM64E_SUB = 0x80000002  # arm64e, with the pointer-auth ABI bit real binaries carry
MH_EXECUTE = 2
MH_DYLIB = 6
LC_SEGMENT_64 = 0x19
LC_ID_DYLIB = 0xD


def _pad8(b: bytes) -> bytes:
    return b + b"\0" * (-len(b) % 8)


def lc_dylib(name: str, cmd: int = pf.LC_LOAD_DYLIB) -> bytes:
    body = _pad8(name.encode() + b"\0")
    return struct.pack("<6I", cmd, 24 + len(body), 24, 2, 0x10000, 0x10000) + body


def lc_rpath(path: str) -> bytes:
    body = _pad8(path.encode() + b"\0")
    # cmdsize must stay a multiple of 8: 12-byte header + body, padded
    raw = struct.pack("<3I", pf.LC_RPATH, 0, 12) + body
    raw = _pad8(raw)
    return raw[:4] + struct.pack("<I", len(raw)) + raw[8:]


def lc_encryption(cryptid: int) -> bytes:
    return struct.pack("<6I", pf.LC_ENCRYPTION_INFO_64, 24, 0x4000, 0x1000, cryptid, 0)


def thin_macho(cmds=(), cputype: int = ARM64, subtype: int = 0, filetype: int = MH_DYLIB,
               body: int = 64) -> bytes:
    """A 64-bit Mach-O header, its load commands, then `body` zero bytes."""
    lcs = b"".join(cmds)
    return struct.pack("<8I", pf.MH_MAGIC_64, cputype, subtype, filetype, len(cmds), len(lcs),
                       0, 0) + lcs + b"\0" * body


def macho32(cputype: int = pf.CPU_TYPE_ARM, subtype: int = 9) -> bytes:
    return struct.pack("<7I", pf.MH_MAGIC, cputype, subtype, MH_DYLIB, 0, 0, 0) + b"\0" * 64


def _arch_of(slice_bytes: bytes) -> tuple[int, int]:
    return struct.unpack_from("<2I", slice_bytes, 4)


def fat_macho(slices, align: int = 14, fat64: bool = False) -> bytes:
    """A fat file holding the given thin slices, each aligned to 2**align bytes."""
    step = 32 if fat64 else 20
    head = struct.pack(">2I", pf.FAT_MAGIC_64 if fat64 else pf.FAT_MAGIC, len(slices))
    table, blobs = b"", b""
    offset = 8 + step * len(slices)
    for s in slices:
        offset += -offset % (1 << align)
        cputype, subtype = _arch_of(s)
        if fat64:
            table += struct.pack(">IIQQII", cputype, subtype, offset, len(s), align, 0)
        else:
            table += struct.pack(">5I", cputype, subtype, offset, len(s), align)
        blobs_at = offset - (8 + step * len(slices))
        blobs += b"\0" * (blobs_at - len(blobs)) + s
        offset += len(s)
    return head + table + blobs


def thin_slice(data: bytes, arch: str = "arm64") -> bytes:
    """The bytes of the `arch` slice of a fat file (the file itself when it is thin and matches)."""
    slices = pf.parse_macho(data) or []
    for s in slices:
        if s.arch == arch:
            if struct.unpack_from(">I", data, 0)[0] in (pf.FAT_MAGIC, pf.FAT_MAGIC_64):
                return data[s.offset:s.offset + s.size]
            return data
    raise ValueError("no such slice")


def set_subtype(slice_bytes: bytes, subtype: int) -> bytes:
    """A thin 64-bit Mach-O with its header's cpusubtype replaced (e.g. arm64 -> arm64e)."""
    return slice_bytes[:8] + struct.pack("<I", subtype) + slice_bytes[12:]


def add_dylib_load(data: bytes, name: str, weak: bool = False):
    """Append an LC_LOAD_DYLIB (or weak) to a thin 64-bit Mach-O, in the padding between the load
    commands and the first section, as install_name_tool does. None when there is no room."""
    magic, _ct, _st, _ft, ncmds, sizeofcmds = struct.unpack_from("<6I", data, 0)
    if magic != pf.MH_MAGIC_64:
        return None
    first = len(data)
    off = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<2I", data, off)
        if cmd == LC_SEGMENT_64:
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            for i in range(nsects):
                sect = off + 72 + i * 80
                sect_off = struct.unpack_from("<I", data, sect + 48)[0]
                if sect_off:
                    first = min(first, sect_off)
        off += size
    new = lc_dylib(name, pf.LC_LOAD_WEAK_DYLIB if weak else pf.LC_LOAD_DYLIB)
    end = 32 + sizeofcmds
    if end + len(new) > first or data[end:end + len(new)].strip(b"\0"):
        return None
    head = struct.pack("<6I", magic, _ct, _st, _ft, ncmds + 1, sizeofcmds + len(new))
    return head + data[24:end] + new + data[end + len(new):]


def make_app_ipa(path: str, files: dict, exe: str = "Test", info: dict = None) -> None:
    """An .ipa with Payload/Test.app/Info.plist and the given app-relative files."""
    plist = {"CFBundleExecutable": exe, "CFBundleIdentifier": "com.example.test"}
    plist.update(info or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Payload/Test.app/Info.plist", plistlib.dumps(plist))
        for rel, data in files.items():
            z.writestr("Payload/Test.app/" + rel, data)


MB_ = 1024 * 1024

MAIN = thin_macho([lc_dylib("/usr/lib/libSystem.B.dylib"), lc_rpath("@executable_path/Frameworks")],
                  filetype=MH_EXECUTE)


# ---- tests ----

class ParserTest(unittest.TestCase):
    def test_thin(self):
        data = thin_macho([lc_dylib("@rpath/A.framework/A"),
                           lc_dylib("@rpath/W.dylib", pf.LC_LOAD_WEAK_DYLIB),
                           lc_rpath("@loader_path/Frameworks"), lc_encryption(1)])
        [s] = pf.parse_macho(data)
        self.assertTrue(s.parsed)
        self.assertEqual(s.arch, "arm64")
        self.assertEqual(s.deps, [("@rpath/A.framework/A", False), ("@rpath/W.dylib", True)])
        self.assertEqual(s.rpaths, ["@loader_path/Frameworks"])
        self.assertEqual(s.cryptid, 1)

    def test_all_dylib_commands(self):
        cmds = [lc_dylib("@rpath/R.dylib", pf.LC_REEXPORT_DYLIB),
                lc_dylib("@rpath/L.dylib", pf.LC_LAZY_LOAD_DYLIB),
                lc_dylib("@rpath/U.dylib", pf.LC_LOAD_UPWARD_DYLIB),
                lc_dylib("@rpath/Me.dylib", LC_ID_DYLIB)]  # its own id: not a dependency
        [s] = pf.parse_macho(thin_macho(cmds))
        self.assertEqual([d for d, _ in s.deps], ["@rpath/R.dylib", "@rpath/L.dylib", "@rpath/U.dylib"])

    def test_arm64e_thin(self):
        [s] = pf.parse_macho(thin_macho(subtype=ARM64E_SUB))
        self.assertEqual(s.arch, "arm64e")

    def test_fat(self):
        a = thin_macho([lc_dylib("@rpath/X.dylib")])
        e = thin_macho([lc_dylib("@rpath/Y.dylib")], subtype=ARM64E_SUB)
        for fat64 in (False, True):
            data = fat_macho([a, e], fat64=fat64)
            slices = pf.parse_macho(data)
            self.assertEqual([s.arch for s in slices], ["arm64", "arm64e"])
            self.assertTrue(all(s.parsed for s in slices))
            self.assertEqual(pf.main_slice(slices).deps, [("@rpath/X.dylib", False)])
            self.assertEqual(thin_slice(data, "arm64e"), e)

    def test_fat_slice_past_the_window(self):
        a = thin_macho([lc_dylib("@rpath/X.dylib")])
        e = thin_macho(subtype=ARM64E_SUB)
        data = fat_macho([e, a])
        cut = data[:len(data) - len(a) + 8]  # the arm64 header is not all there
        slices = pf.parse_macho(cut)
        self.assertEqual([s.arch for s in slices], ["arm64e", "arm64"])
        self.assertFalse(slices[1].parsed)
        self.assertEqual(pf.main_slice(slices), slices[0])

    def test_fat_with_32_bit(self):
        slices = pf.parse_macho(fat_macho([macho32(), thin_macho()]))
        self.assertEqual([s.arch for s in slices], ["arm", "arm64"])
        self.assertFalse(slices[0].parsed)

    def test_header_disagrees_with_fat_table(self):
        a = thin_macho([lc_dylib("@rpath/X.dylib")])
        data = bytearray(fat_macho([a]))
        struct.pack_into(">I", data, 12, ARM64E_SUB)  # table says arm64e, header says arm64
        [s] = pf.parse_macho(bytes(data))
        self.assertEqual(s.arch, "arm64e")
        self.assertFalse(s.parsed)

    def test_not_macho(self):
        for data in (b"", b"\xcf\xfa", b"PK\3\4" + b"\0" * 60, b"\x89PNG" + b"\0" * 60,
                     struct.pack(">2I", pf.FAT_MAGIC, 50) + b"\0" * 64,  # Java class magic
                     struct.pack(">2I", pf.FAT_MAGIC, 0) + b"\0" * 64,
                     struct.pack(">2I", pf.FAT_MAGIC, 2) + b"\0" * 8):
            self.assertIsNone(pf.parse_macho(data), data[:12])

    def test_zero_cmdsize_and_bad_offsets(self):
        bad = struct.pack("<2I", pf.LC_LOAD_DYLIB, 0) + b"\0" * 16
        [s] = pf.parse_macho(thin_macho([bad, lc_dylib("@rpath/X.dylib")]))
        self.assertEqual(s.deps, [])
        far = struct.pack("<6I", pf.LC_LOAD_DYLIB, 24, 9999, 0, 0, 0)
        [s] = pf.parse_macho(thin_macho([far]))
        self.assertEqual(s.deps, [])
        nonul = struct.pack("<6I", pf.LC_LOAD_DYLIB, 32, 24, 0, 0, 0) + b"@rpath/A"
        [s] = pf.parse_macho(thin_macho([nonul]))
        self.assertEqual(s.deps, [("@rpath/A", False)])

    def test_huge_ncmds(self):
        data = bytearray(thin_macho([lc_dylib("@rpath/X.dylib")]))
        struct.pack_into("<I", data, 16, 0xFFFFFFFF)
        [s] = pf.parse_macho(bytes(data))
        self.assertEqual(s.deps, [("@rpath/X.dylib", False)])

    def test_truncated_and_random_never_raise(self):
        good = fat_macho([thin_macho([lc_dylib("@rpath/A.dylib"), lc_rpath("@loader_path")]),
                          thin_macho([lc_encryption(1)], subtype=ARM64E_SUB)], align=6)
        for n in range(len(good) + 1):
            pf.parse_macho(good[:n])
        rnd = random.Random(7)
        for _ in range(2000):
            head = rnd.choice([b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b""])
            pf.parse_macho(head + bytes(rnd.getrandbits(8) for _ in range(rnd.randrange(0, 200))))
        mutated = bytearray(good)
        for _ in range(2000):
            i = rnd.randrange(len(mutated))
            old = mutated[i]
            mutated[i] = rnd.getrandbits(8)
            pf.parse_macho(bytes(mutated))
            mutated[i] = old

    def test_add_dylib_load(self):
        seg = struct.pack("<2I16s4Q2i2I", LC_SEGMENT_64, 72 + 80, b"__TEXT", 0, 0x1000, 0, 0x1000,
                          5, 5, 1, 0)
        sect = struct.pack("<16s16s2Q8I", b"__text", b"__TEXT", 0, 4, 0x400, 2, 0, 0, 0, 0, 0, 0)
        data = thin_macho([seg + sect], body=0x400)
        out = add_dylib_load(data, "@rpath/Missing.framework/Missing")
        self.assertEqual(len(out), len(data))
        [s] = pf.parse_macho(out)
        self.assertEqual(s.deps, [("@rpath/Missing.framework/Missing", False)])
        self.assertIsNone(add_dylib_load(thin_macho([seg + sect], body=0x10), "@rpath/" + "x" * 2000))


class HelpersTest(unittest.TestCase):
    def test_dup_item(self):
        self.assertEqual(pf.dup_item("[?] iGameGod.dylib already existed, replacing"), "iGameGod.dylib")
        self.assertEqual(pf.dup_item("\x1b[93m[?]\x1b[0m /x/y/Tweak.dylib already existed, replacing"),
                         "Tweak.dylib")
        self.assertIsNone(pf.dup_item("[*] injected Tweak.dylib"))
        self.assertIsNone(pf.dup_item(None))
        hostile = pf.dup_item("[?] ‮evil\x07" + "A" * 200 + " already existed, replacing")
        self.assertNotIn("‮", hostile)
        self.assertNotIn("\x07", hostile)
        self.assertLessEqual(len(hostile), pf.MAX_TEXT)
        lines = ["[?] A already existed, replacing"] * 3 + ["[?] B already existed, replacing"]
        self.assertEqual(pf.dup_items(lines), ["A", "B"])

    def test_clip(self):
        self.assertEqual(pf.clip("a\nb‏ c"), "a b c")
        long = "Frameworks/" + "x" * 100 + "/End.dylib"
        self.assertTrue(pf.clip(long, keep_tail=True).endswith("/End.dylib"))
        self.assertEqual(len(pf.clip(long, keep_tail=True)), pf.MAX_TEXT)
        self.assertEqual(pf.clip(None), "")

    def test_system_paths(self):
        for p in ("/usr/lib/libSystem.B.dylib", "/usr/lib/libc++.1.dylib", "/usr/lib/libobjc.A.dylib",
                  "/usr/lib/libz.1.dylib", "/usr/lib/libsqlite3.dylib", "/usr/lib/libiconv.2.dylib",
                  "/usr/lib/swift/libswiftCore.dylib", "/usr/lib/libxml2.2.dylib",
                  "/usr/lib/libresolv.9.dylib", "/usr/lib/libbz2.1.0.dylib",
                  "/System/Library/Frameworks/UIKit.framework/UIKit"):
            self.assertTrue(pf.is_system_path(p), p)
        for p in ("/usr/lib/libsubstrate.dylib", "/usr/lib/libhooker.dylib",
                  "/Library/Frameworks/CydiaSubstrate.framework/CydiaSubstrate",
                  "/var/jb/usr/lib/libellekit.dylib"):
            self.assertFalse(pf.is_system_path(p), p)

    def test_resolves(self):
        files = {"Payload/T.app/Frameworks/A.framework/A", "Payload/T.app/Frameworks/B.dylib",
                 "Payload/T.app/Lib/C.dylib"}
        exe_dir = "Payload/T.app"
        main_rp = [("@executable_path/Frameworks", exe_dir)]
        bin_ = "Payload/T.app/Frameworks/X.dylib"
        self.assertTrue(pf.resolves("@rpath/A.framework/A", bin_, main_rp, exe_dir, files))
        self.assertTrue(pf.resolves("@rpath/B.dylib", bin_, main_rp, exe_dir, files))
        self.assertFalse(pf.resolves("@rpath/B.dylib", bin_, [], exe_dir, files))
        self.assertTrue(pf.resolves("@loader_path/B.dylib", bin_, [], exe_dir, files))
        self.assertTrue(pf.resolves("@executable_path/Lib/C.dylib", bin_, [], exe_dir, files))
        self.assertTrue(pf.resolves("@loader_path/../Lib/C.dylib", bin_, [], exe_dir, files))
        # An rpath relative to the binary that declared it.
        own = [("@loader_path/..", "Payload/T.app/Frameworks/A.framework")]
        self.assertTrue(pf.resolves("@rpath/B.dylib", "Payload/T.app/Frameworks/A.framework/A",
                                    own, exe_dir, files))
        # The Swift runtime ships with iOS; other absolute rpaths do not count.
        swift = [("/usr/lib/swift", exe_dir)]
        self.assertTrue(pf.resolves("@rpath/libswiftCore.dylib", bin_, swift, exe_dir, files))
        self.assertFalse(pf.resolves("@rpath/Z.dylib", bin_, [("/var/jb/usr/lib", exe_dir)],
                                     exe_dir, files))
        # Paths that leave the bundle never resolve to a member.
        self.assertFalse(pf.resolves("@executable_path/../../x", bin_, [], exe_dir, files))


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.n = 0

    def ipa(self, files, **kw):
        self.n += 1
        path = os.path.join(self.dir, f"o{self.n}.ipa")
        make_app_ipa(path, files, **kw)
        return path

    def codes(self, warnings):
        return [(w["code"], w["name"], w["detail"]) for w in warnings]

    def test_clean(self):
        dep = thin_macho([lc_dylib("/usr/lib/libSystem.B.dylib")])
        tweak = thin_macho([lc_dylib("@rpath/A.framework/A"), lc_dylib("@rpath/libswiftCore.dylib"),
                            lc_dylib("/System/Library/Frameworks/UIKit.framework/UIKit"),
                            lc_rpath("/usr/lib/swift")])
        path = self.ipa({"Test": MAIN, "Frameworks/A.framework/A": dep,
                         "Frameworks/A.framework/Info.plist": b"x", "Frameworks/T.dylib": tweak,
                         "Frameworks/A.framework/_CodeSignature/CodeResources": b"x"})
        self.assertEqual(pf.scan(path), ([], True))
        self.assertEqual(pf.check(path, thin=True), [])

    def test_missing_dep_and_weak(self):
        tweak = thin_macho([lc_dylib("@rpath/Missing.framework/Missing"),
                            lc_dylib("@rpath/Gone.dylib", pf.LC_LOAD_WEAK_DYLIB),
                            lc_dylib("@loader_path/Nope.dylib")])
        w, complete = pf.scan(self.ipa({"Test": MAIN, "Frameworks/Tweak.dylib": tweak}))
        self.assertTrue(complete)
        self.assertEqual(self.codes(w), [
            ("missing_dep", "Frameworks/Tweak.dylib", "@rpath/Missing.framework/Missing"),
            ("missing_dep", "Frameworks/Tweak.dylib", "@loader_path/Nope.dylib"),
            ("missing_weak", "Frameworks/Tweak.dylib", "@rpath/Gone.dylib")])

    def test_main_rpaths_used_and_main_checked(self):
        main = thin_macho([lc_dylib("@rpath/Tweak.dylib"), lc_dylib("@rpath/Lost.dylib")],
                          filetype=MH_EXECUTE)  # no rpaths at all
        w, _ = pf.scan(self.ipa({"Test": main, "Frameworks/Tweak.dylib": thin_macho()}))
        self.assertEqual(self.codes(w), [("missing_dep", "Test", "@rpath/Tweak.dylib"),
                                         ("missing_dep", "Test", "@rpath/Lost.dylib")])
        w, _ = pf.scan(self.ipa({"Test": MAIN, "Frameworks/Tweak.dylib":
                                 thin_macho([lc_dylib("@rpath/Other.dylib")]),
                                 "Frameworks/Other.dylib": thin_macho()}))
        self.assertEqual(w, [])

    def test_executable_from_info_plist(self):
        main = thin_macho([lc_dylib("@rpath/Lost.dylib")], filetype=MH_EXECUTE)
        w, _ = pf.scan(self.ipa({"RealExe": main}, exe="RealExe"))
        self.assertEqual(self.codes(w), [("missing_dep", "RealExe", "@rpath/Lost.dylib")])

    def test_loose_dylib(self):
        loose = thin_macho([lc_dylib("@rpath/Lost.dylib"),
                            lc_dylib("/Library/MobileSubstrate/DynamicLibraries/X.dylib")],
                           subtype=ARM64E_SUB)
        w, _ = pf.scan(self.ipa({"Test": MAIN, "Loose.dylib": loose}))
        self.assertEqual(self.codes(w), [
            ("missing_dep", "Loose.dylib", "@rpath/Lost.dylib"),
            ("jb_path", "Loose.dylib", "/Library/MobileSubstrate/DynamicLibraries/X.dylib"),
            ("arm64e", "Loose.dylib", pf.ARM64E_ONLY)])

    def test_jb_path(self):
        fw = thin_macho([lc_dylib("/Library/Frameworks/CydiaSubstrate.framework/CydiaSubstrate"),
                         lc_dylib("/usr/lib/libsubstrate.dylib"), lc_dylib("/var/jb/usr/lib/libx.dylib"),
                         lc_dylib("/usr/lib/libc++.1.dylib"), lc_dylib("/usr/lib/swift/libswiftUIKit.dylib")])
        w, _ = pf.scan(self.ipa({"Test": MAIN, "Frameworks/F.framework/F": fw}))
        self.assertEqual([c for c, _, _ in self.codes(w)], ["jb_path"] * 3)
        self.assertEqual(w[1]["detail"], "/usr/lib/libsubstrate.dylib")

    def test_jb_path_not_for_the_main_executable(self):
        main = thin_macho([lc_dylib("/usr/lib/libsubstrate.dylib"), lc_dylib("/usr/lib/libodd.dylib")],
                          filetype=MH_EXECUTE)
        self.assertEqual(pf.check(self.ipa({"Test": main})), [])

    def test_per_code_cap_keeps_a_late_severe_one(self):
        files = {"Test": MAIN}
        for i in range(25):  # sorted before Z.dylib, all arm64e only
            files[f"Frameworks/A{i:02d}.dylib"] = thin_macho(
                [lc_dylib(f"@rpath/W{j}.dylib", pf.LC_LOAD_WEAK_DYLIB) for j in range(10)],
                subtype=ARM64E_SUB)
        files["Frameworks/Z.dylib"] = thin_macho([lc_dylib("@rpath/Strong.dylib")])
        w, _ = pf.scan(self.ipa(files))
        self.assertEqual(len(w), pf.MAX_WARNINGS)
        self.assertEqual(w[0]["code"], "missing_dep")
        self.assertEqual(w[0]["name"], "Frameworks/Z.dylib")

    def test_arm64e_only_when_thin_off(self):
        fat = fat_macho([thin_macho(), thin_macho(subtype=ARM64E_SUB)])
        path = self.ipa({"Test": MAIN, "Frameworks/Fat.dylib": fat})
        self.assertEqual(self.codes(pf.check(path, thin=False)), [("arm64e", "Frameworks/Fat.dylib", "")])
        self.assertEqual(pf.check(path, thin=True), [])
        # The main executable is never flagged for arm64e.
        main_e = thin_macho([lc_rpath("@executable_path/Frameworks")], subtype=ARM64E_SUB,
                            filetype=MH_EXECUTE)
        self.assertEqual(pf.check(self.ipa({"Test": main_e})), [])

    def test_arm64e_only_whatever_thin_says(self):
        # cyan's Thin (lipo -thin arm64) leaves a binary with no arm64 slice as it is.
        only = thin_macho(subtype=ARM64E_SUB)
        fat_e = fat_macho([macho32(), thin_macho(subtype=ARM64E_SUB)])
        path = self.ipa({"Test": MAIN, "Frameworks/E.dylib": only, "Frameworks/F.dylib": fat_e})
        want = [("arm64e", "Frameworks/E.dylib", pf.ARM64E_ONLY),
                ("arm64e", "Frameworks/F.dylib", pf.ARM64E_ONLY)]
        for thin in (False, True):
            self.assertEqual(self.codes(pf.check(path, thin=thin)), want, thin)

    def test_no_arm64(self):
        path = self.ipa({"Test": MAIN, "Frameworks/Old.dylib": fat_macho([macho32()]),
                         "Frameworks/X86.dylib": thin_macho(cputype=0x01000007)})
        self.assertEqual(self.codes(pf.check(path, thin=True)),
                         [("no_arm64", "Frameworks/Old.dylib", ""), ("no_arm64", "Frameworks/X86.dylib", "")])

    def test_encrypted(self):
        path = self.ipa({"Test": thin_macho([lc_encryption(1)], filetype=MH_EXECUTE),
                         "Frameworks/E.framework/E": thin_macho([lc_encryption(1)]),
                         "Frameworks/D.dylib": thin_macho([lc_encryption(0)])})
        self.assertEqual(self.codes(pf.check(path)), [("encrypted", "Frameworks/E.framework/E", "")])

    def test_dup(self):
        path = self.ipa({"Test": MAIN})
        lines = ["[*] injected X.dylib", "[?] iGameGod.dylib already existed, replacing"]
        w = pf.check(path, replaced=pf.dup_items(lines))
        self.assertEqual(self.codes(w), [("dup", "iGameGod.dylib", "")])
        self.assertEqual(self.codes(pf.check(path, replaced=["a/Already.dylib", "", None, "\x07"])),
                         [("dup", "Already.dylib", "")])

    def test_severity_order_and_cap(self):
        files = {"Test": MAIN}
        weak = [lc_dylib(f"@rpath/W{i}.dylib", pf.LC_LOAD_WEAK_DYLIB) for i in range(30)]
        files["Frameworks/Weak.dylib"] = thin_macho(weak)
        files["Frameworks/Z.dylib"] = thin_macho([lc_dylib("@rpath/Strong.dylib")])
        w, _ = pf.scan(self.ipa(files), replaced=["D.dylib"])
        self.assertEqual(len(w), pf.MAX_WARNINGS)
        self.assertEqual(w[0], {"code": "missing_dep", "name": "Frameworks/Z.dylib",
                                "detail": "@rpath/Strong.dylib"})
        self.assertEqual(w[1]["code"], "dup")
        self.assertTrue(all(x["code"] == "missing_weak" for x in w[2:]))
        order = [pf.CODES.index(x["code"]) for x in w]
        self.assertEqual(order, sorted(order))

    def test_dedupe(self):
        fw = thin_macho([lc_dylib("@rpath/Lost.dylib"), lc_dylib("@rpath/Lost.dylib")])
        w = pf.check(self.ipa({"Test": MAIN, "Frameworks/F.dylib": fw}),
                     replaced=["A.dylib", "A.dylib"])
        self.assertEqual(len(w), 2)

    def test_hostile_names(self):
        evil = "Frameworks/‮<b>" + "y" * 90 + "\x07.dylib"
        fw = thin_macho([lc_dylib("@rpath/‮" + "z" * 100 + ".dylib")])
        w = pf.check(self.ipa({"Test": MAIN, evil: fw}))
        self.assertEqual(len(w), 1)
        for v in (w[0]["name"], w[0]["detail"]):
            self.assertLessEqual(len(v), pf.MAX_TEXT)
            self.assertNotIn("‮", v)
            self.assertNotIn("\x07", v)
        self.assertTrue(w[0]["name"].endswith(".dylib"))

    def test_shape(self):
        fw = thin_macho([lc_dylib("@rpath/Lost.dylib")], subtype=ARM64E_SUB)
        for w in pf.check(self.ipa({"Test": MAIN, "Frameworks/F.dylib": fw}), replaced=["X"]):
            self.assertEqual(set(w), {"code", "name", "detail"})
            self.assertIn(w["code"], pf.CODES)
            self.assertTrue(all(isinstance(v, str) for v in w.values()))

    def test_max_macho(self):
        files = {"Test": MAIN}
        for i in range(12):
            files[f"Frameworks/L{i:02d}.dylib"] = thin_macho([lc_dylib("@rpath/Lost.dylib")])
        w, complete = pf.scan(self.ipa(files), max_macho=5)
        self.assertFalse(complete)
        self.assertEqual(len(w), 4)  # main (clean) + the first 4 dylibs, in name order
        self.assertEqual([x["name"] for x in w], [f"Frameworks/L{i:02d}.dylib" for i in range(4)])

    def test_default_limit_over_300(self):
        files = {"Test": MAIN}
        small = thin_macho(body=0)
        for i in range(pf.MAX_MACHO + 5):
            files[f"Frameworks/L{i:03d}.dylib"] = small
        w, complete = pf.scan(self.ipa(files))
        self.assertFalse(complete)
        self.assertEqual(w, [])

    def test_time_box(self):
        files = {"Test": MAIN, "Frameworks/A.dylib": thin_macho([lc_dylib("@rpath/Lost.dylib")])}
        path = self.ipa(files)
        t = [0.0]

        def clock():
            t[0] += 1.0
            return t[0]

        w, complete = pf.scan(path, time_limit=2.5, clock=clock, replaced=["D.dylib"])
        self.assertFalse(complete)
        self.assertEqual(self.codes(w), [("dup", "D.dylib", "")])  # what was found so far stays

    def test_never_raises(self):
        bad = os.path.join(self.dir, "bad.ipa")
        with open(bad, "wb") as f:
            f.write(b"ipa!")
        self.assertEqual(pf.scan(bad), ([], False))
        self.assertEqual(pf.scan(os.path.join(self.dir, "missing.ipa")), ([], False))
        self.assertEqual(pf.check(bad, replaced=["X.dylib"]), [{"code": "dup", "name": "X.dylib",
                                                               "detail": ""}])
        no_app = os.path.join(self.dir, "noapp.ipa")
        with zipfile.ZipFile(no_app, "w") as z:
            z.writestr("Payload/readme", b"x")
        self.assertEqual(pf.scan(no_app), ([], False))

    def test_bad_info_plist_and_members(self):
        path = os.path.join(self.dir, "odd.ipa")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("Payload/Test.app/Info.plist", b"not a plist")
            z.writestr("Payload/Test.app/Test", thin_macho([lc_dylib("@rpath/Lost.dylib")]))
            z.writestr("Payload/Test.app/Frameworks/Java", struct.pack(">2I", pf.FAT_MAGIC, 45) + b"\0" * 8)
            z.writestr("Payload/Test.app/Frameworks/Empty.dylib", b"")
            z.writestr("Payload/Test.app/Frameworks/Junk.dylib", os.urandom(300))
        w, complete = pf.scan(path)
        self.assertTrue(complete)
        self.assertEqual(self.codes(w), [("missing_dep", "Test", "@rpath/Lost.dylib")])

    def armv7_first(self, arm64: bytes, filetype: int = MH_EXECUTE) -> bytes:
        """A fat armv7 + arm64 file whose arm64 slice starts past READ_LIMIT (fat tables list
        slices by cputype, so an old universal binary's armv7 slice comes first)."""
        big32 = struct.pack("<7I", pf.MH_MAGIC, pf.CPU_TYPE_ARM, 9, filetype, 0, 0, 0) \
            + b"\0" * (pf.READ_LIMIT + MB_)
        fat = fat_macho([big32, arm64])
        sl = pf.parse_macho(fat[:pf.READ_LIMIT])
        assert [(s.arch, s.parsed) for s in sl] == [("arm", False), ("arm64", False)], sl
        return fat

    def test_main_arm64_slice_past_the_read_window(self):
        main = self.armv7_first(MAIN)
        tweak = thin_macho([lc_dylib("@rpath/CydiaSubstrate.framework/CydiaSubstrate")])
        files = {"Test": main, "Frameworks/Tweak.dylib": tweak,
                 "Frameworks/CydiaSubstrate.framework/CydiaSubstrate": thin_macho()}
        self.assertEqual(pf.scan(self.ipa(files)), ([], True))
        # The main executable's own load commands are checked from that slice too.
        lost = self.armv7_first(thin_macho([lc_dylib("@rpath/Lost.dylib")], filetype=MH_EXECUTE))
        w, complete = pf.scan(self.ipa({"Test": lost}))
        self.assertTrue(complete)
        self.assertEqual(self.codes(w), [("missing_dep", "Test", "@rpath/Lost.dylib")])

    def test_framework_arm64_slice_past_the_read_window(self):
        fw = self.armv7_first(thin_macho([lc_dylib("@rpath/Lost.dylib"), lc_encryption(1)]), MH_DYLIB)
        w, complete = pf.scan(self.ipa({"Test": MAIN, "Frameworks/F.framework/F": fw}))
        self.assertTrue(complete)
        self.assertEqual(self.codes(w), [("missing_dep", "Frameworks/F.framework/F", "@rpath/Lost.dylib"),
                                         ("encrypted", "Frameworks/F.framework/F", "")])

    def test_main_load_commands_unknown(self):
        # The late slice can't be read: no false missing_dep for @rpath deps of other binaries,
        # and the result says it is incomplete. Other checks still run.
        main = self.armv7_first(MAIN)
        tweak = thin_macho([lc_dylib("@rpath/CydiaSubstrate.framework/CydiaSubstrate"),
                            lc_dylib("@loader_path/Nope.dylib")])
        path = self.ipa({"Test": main, "Frameworks/Tweak.dylib": tweak})

        def boom(*a, **k):
            raise OSError("x")

        old = pf._read_at
        pf._read_at = boom
        try:
            w, complete = pf.scan(path)
        finally:
            pf._read_at = old
        self.assertFalse(complete)
        self.assertEqual(self.codes(w), [("missing_dep", "Frameworks/Tweak.dylib", "@loader_path/Nope.dylib")])
        # A main executable with no arm64 code at all: same.
        w, complete = pf.scan(self.ipa({"Test": fat_macho([macho32()]), "Frameworks/Tweak.dylib": tweak}))
        self.assertFalse(complete)
        self.assertEqual([c for c, _, _ in self.codes(w)], ["missing_dep"])

    def test_late_slice_past_the_offset_cap(self):
        main = self.armv7_first(thin_macho([lc_dylib("@rpath/Lost.dylib")], filetype=MH_EXECUTE))
        old = pf.MAX_SLICE_OFFSET
        pf.MAX_SLICE_OFFSET = pf.READ_LIMIT
        try:
            w, complete = pf.scan(self.ipa({"Test": main}))
        finally:
            pf.MAX_SLICE_OFFSET = old
        self.assertEqual((w, complete), ([], False))

    def test_reads_at_most_the_limit(self):
        big = thin_macho([lc_dylib("@rpath/Lost.dylib")], body=pf.READ_LIMIT + 4096)
        reads = []
        real = pf._read

        def spy(zf, zi, limit):
            reads.append(limit)
            return real(zf, zi, limit)

        old = pf._read
        pf._read = spy
        try:
            w = pf.check(self.ipa({"Test": MAIN, "Frameworks/Big.dylib": big}))
        finally:
            pf._read = old
        self.assertEqual(len(w), 1)
        self.assertTrue(all(n <= pf.READ_LIMIT + 1 for n in reads))


if __name__ == "__main__":
    unittest.main()
