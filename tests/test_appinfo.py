import os
import plistlib
import struct
import tempfile
import unittest
import zipfile
from unittest import mock

from bot import appinfo

MIB = 1024 * 1024

BASE = {
    "CFBundleDisplayName": "My App",
    "CFBundleName": "MyApp",
    "CFBundleIdentifier": "com.example.myapp",
    "CFBundleShortVersionString": "1.2.3",
    "CFBundleVersion": "456",
    "MinimumOSVersion": "15.0",
}

EXPECTED = {
    "name": "My App",
    "bundle_id": "com.example.myapp",
    "version": "1.2.3",
    "build": "456",
    "min_os": "15.0",
    "n_ext": 0,
    "has_watch": False,
    "known": [],
    "loose_dylibs": 0,
}


def xml(d):
    return plistlib.dumps(d, fmt=plistlib.FMT_XML)


def binary(d):
    return plistlib.dumps(d, fmt=plistlib.FMT_BINARY)


class AppInfoTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = self._td.name
        self.n = 0

    def tearDown(self):
        self._td.cleanup()

    # helpers -------------------------------------------------------------
    def zip_bytes(self, entries, compression=zipfile.ZIP_DEFLATED):
        path = self.path()
        with zipfile.ZipFile(path, "w", compression) as zf:
            for name, data in entries.items():
                zf.writestr(name, data)
        return path

    def path(self):
        self.n += 1
        return os.path.join(self.dir, "app%d.ipa" % self.n)

    def snapshot(self):
        out = {}
        for root, dirs, files in os.walk(self.dir):
            for name in dirs + files:
                p = os.path.join(root, name)
                st = os.stat(p)
                out[os.path.relpath(p, self.dir)] = (st.st_size, st.st_mtime_ns)
        return out

    def read(self, path, max_entries=200000):
        before = self.snapshot()
        result = appinfo.read_info(path, max_entries)
        self.assertEqual(before, self.snapshot(), "read_info changed the temp dir")
        return result

    def read_no_zipfile(self, path, max_entries=200000):
        with mock.patch.object(appinfo.zipfile, "ZipFile") as zf:
            result = self.read(path, max_entries)
        zf.assert_not_called()
        return result

    @staticmethod
    def patch_bytes(path, offset, data):
        with open(path, "r+b") as f:
            f.seek(offset)
            f.write(data)

    @staticmethod
    def eocd_pos(path):
        with open(path, "rb") as f:
            raw = f.read()
        pos = raw.rfind(b"PK\x05\x06")
        assert pos >= 0
        return pos

    # happy paths ---------------------------------------------------------
    def test_xml_plist(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE), "Payload/A.app/A": b"\0" * 100})
        self.assertEqual(self.read(p), EXPECTED)

    def test_binary_plist(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": binary(BASE)})
        self.assertEqual(self.read(p), EXPECTED)

    def test_stored_entry(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)}, zipfile.ZIP_STORED)
        self.assertEqual(self.read(p), EXPECTED)

    def test_name_falls_back_to_bundle_name(self):
        d = dict(BASE)
        del d["CFBundleDisplayName"]
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(d)})
        self.assertEqual(self.read(p)["name"], "MyApp")

    def test_missing_and_non_string_values(self):
        d = {"CFBundleIdentifier": 5, "CFBundleVersion": ["x"], "MinimumOSVersion": True}
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(d)})
        info = self.read(p)
        for key in ("name", "bundle_id", "version", "build", "min_os"):
            self.assertIsNone(info[key], key)

    def test_plugins_and_watch_counted(self):
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/A.app/PlugIns/Share.appex/": b"",
            "Payload/A.app/PlugIns/Share.appex/Info.plist": xml({}),
            "Payload/A.app/PlugIns/Share.appex/Share": b"x",
            "Payload/A.app/PlugIns/Widget.appex/Widget": b"x",
            "Payload/A.app/PlugIns/readme.txt": b"x",
            "Payload/A.app/Watch/W.app/Info.plist": xml({"CFBundleName": "W"}),
        })
        info = self.read(p)
        self.assertEqual(info["n_ext"], 2)
        self.assertTrue(info["has_watch"])
        self.assertEqual(info["name"], "My App")

    def test_known_items_detected(self):
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/A.app/Frameworks/CydiaSubstrate.framework/": b"",
            "Payload/A.app/Frameworks/CydiaSubstrate.framework/CydiaSubstrate": b"x",
            "Payload/A.app/Frameworks/iGameGod.framework/iGameGod": b"x",
            "Payload/A.app/iGameGodLoader.dylib": b"x",
            "Payload/A.app/Frameworks/libellekit.dylib": b"x",
            "Payload/A.app/Frameworks/Cephei.framework/Cephei": b"x",
        })
        info = self.read(p)
        self.assertEqual(info["known"], ["iGameGod", "CydiaSubstrate", "ElleKit", "Cephei"])
        self.assertEqual(info["loose_dylibs"], 0)  # known items are not counted again
        self.assertEqual(info["name"], "My App")

    def test_known_items_case_and_orion_substrate(self):
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/A.app/Frameworks/ORION.framework/Orion": b"x",
            "Payload/A.app/Frameworks/libsubstrate.dylib": b"x",
            "Payload/A.app/Frameworks/ElleKit.framework/ElleKit": b"x",
        })
        self.assertEqual(self.read(p)["known"], ["CydiaSubstrate", "ElleKit", "Orion"])

    def test_loose_dylibs_counted(self):
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/A.app/Speed.dylib": b"x",
            "Payload/A.app/Frameworks/Menu.dylib": b"x",
            "Payload/A.app/Frameworks/libswiftCore.dylib": b"x",      # Apple's Swift runtime
            "Payload/A.app/Frameworks/Real.framework/inner.dylib": b"x",  # inside a framework
            "Payload/A.app/PlugIns/W.appex/Ext.dylib": b"x",           # not the app's own folder
            "Payload/A.app/Frameworks/dir.dylib/": b"",                # a folder
            "Payload/A.app/.dylib": b"x",
            "Payload/B.dylib": b"x",                                   # outside the .app
        })
        info = self.read(p)
        self.assertEqual(info["loose_dylibs"], 2)
        self.assertEqual(info["known"], [])

    def test_known_labels_are_fixed_strings(self):
        # Hostile look-alike names never reach the card: only the fixed labels are returned.
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/A.app/Frameworks/iGameGod.framework.evil/x": b"x",
            "Payload/A.app/Frameworks/<b>iGameGod</b>.framework/x": b"x",
        })
        self.assertEqual(self.read(p)["known"], [])

    def test_strips_control_and_bidi_and_cuts(self):
        d = dict(BASE)
        d["CFBundleDisplayName"] = "Ev‮il‏⁦N\u0007a​me⁩" + "x" * 100
        d["CFBundleIdentifier"] = "com.‎example"
        p = self.zip_bytes({"Payload/A.app/Info.plist": binary(d)})
        info = self.read(p)
        self.assertEqual(info["name"], ("EvilName" + "x" * 100)[:64])
        self.assertEqual(len(info["name"]), 64)
        self.assertEqual(info["bundle_id"], "com.example")
        for ch in info["name"]:
            self.assertNotIn(ch, "‮‏⁦\u0007​⁩")

    # refusals ------------------------------------------------------------
    def test_two_apps(self):
        p = self.zip_bytes({
            "Payload/A.app/Info.plist": xml(BASE),
            "Payload/B.app/Info.plist": xml(BASE),
        })
        self.assertIsNone(self.read(p))

    def test_missing_info_plist(self):
        p = self.zip_bytes({"Payload/A.app/A": b"bin"})
        self.assertIsNone(self.read(p))

    def test_only_watch_info_plist(self):
        p = self.zip_bytes({"Payload/A.app/Watch/W.app/Info.plist": xml(BASE)})
        self.assertIsNone(self.read(p))

    def test_wrong_path_shapes(self):
        for name in ("Payload/A.app/Info.plist/", "Payload/A/Info.plist", "x/Payload/A.app/Info.plist",
                     "Payload/A.app/info.plist", "Payload/.app/Info.plist"):
            p = self.zip_bytes({name: xml(BASE)})
            self.assertIsNone(self.read(p), name)

    def test_declared_size_2mib(self):
        d = dict(BASE)
        d["Pad"] = "a" * (2 * MIB)
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(d)})
        with zipfile.ZipFile(p) as zf:
            self.assertLess(zf.getinfo("Payload/A.app/Info.plist").compress_size, MIB)
        self.assertIsNone(self.read(p))

    def _lying(self, compression, new_size):
        d = dict(BASE)
        d["Pad"] = "a" * (MIB + 1000)
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(d)}, compression)
        with open(p, "rb") as f:
            raw = f.read()
        # local header: uncompressed size at +22 (compressed at +18)
        loc = raw.find(b"PK\x03\x04")
        cen = raw.rfind(b"PK\x01\x02")
        size = struct.pack("<L", new_size)
        self.patch_bytes(p, loc + 22, size)
        self.patch_bytes(p, cen + 24, size)
        if compression == zipfile.ZIP_STORED:
            self.patch_bytes(p, loc + 18, size)
            self.patch_bytes(p, cen + 20, size)
        with zipfile.ZipFile(p) as zf:
            self.assertEqual(zf.getinfo("Payload/A.app/Info.plist").file_size, new_size)
        return p

    # The two tests below only prove that an entry whose declared size is smaller than its real
    # stream yields None (zipfile stops at the declared size, so the CRC or the plist parse fails).
    # They do not reach the read(MAX_PLIST + 1) cap: test_plist_read_is_bounded covers that.
    def test_lying_header_smaller_than_stream_deflated(self):
        self.assertIsNone(self.read(self._lying(zipfile.ZIP_DEFLATED, 1000)))

    def test_lying_header_smaller_than_stream_stored(self):
        self.assertIsNone(self.read(self._lying(zipfile.ZIP_STORED, 1000)))

    def test_plist_read_is_bounded(self):
        # The member stream may yield more than its header says: read() must be capped at 1 MiB + 1
        # and anything longer refused before parsing. Observed directly, not via CRC failures.
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        asked = []

        class Endless:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                asked.append(n)
                return b"a" * (n if n is not None and n >= 0 else 2 * MIB)

        with mock.patch.object(zipfile.ZipFile, "open", lambda *a, **k: Endless()), \
                mock.patch.object(appinfo, "load_plist_dict", return_value=dict(BASE)) as parse:
            self.assertIsNone(self.read(p))
        self.assertEqual(asked, [appinfo.MAX_PLIST + 1])
        parse.assert_not_called()

    def test_plist_read_exactly_at_limit_is_parsed(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})

        class Full:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                return b"a" * appinfo.MAX_PLIST

        with mock.patch.object(zipfile.ZipFile, "open", lambda *a, **k: Full()), \
                mock.patch.object(appinfo, "load_plist_dict", return_value=dict(BASE)) as parse:
            self.assertEqual(self.read(p), EXPECTED)
        parse.assert_called_once()

    def test_encrypted_flag(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with open(p, "rb") as f:
            raw = f.read()
        loc = raw.find(b"PK\x03\x04")
        cen = raw.rfind(b"PK\x01\x02")
        flags = struct.unpack_from("<H", raw, cen + 8)[0] | 1
        self.patch_bytes(p, loc + 6, struct.pack("<H", flags))
        self.patch_bytes(p, cen + 8, struct.pack("<H", flags))
        self.assertIsNone(self.read(p))

    def test_entity(self):
        data = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<!DOCTYPE plist [<!ENTITY a "aaaaaaaaaa">]>\n'
                b'<plist version="1.0"><dict><key>CFBundleName</key><string>&a;</string></dict></plist>\n')
        p = self.zip_bytes({"Payload/A.app/Info.plist": data})
        self.assertIsNone(self.read(p))

    def test_non_dict_root(self):
        for data in (xml(["a", "b"]), binary("str")):
            p = self.zip_bytes({"Payload/A.app/Info.plist": data})
            self.assertIsNone(self.read(p))

    def test_garbage_plist(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": b"not a plist at all"})
        self.assertIsNone(self.read(p))

    def test_non_zip(self):
        p = self.path()
        with open(p, "wb") as f:
            f.write(b"this is not a zip file" * 100)
        self.assertIsNone(self.read_no_zipfile(p))
        empty = self.path()
        open(empty, "wb").close()
        self.assertIsNone(self.read_no_zipfile(empty))

    def test_missing_file(self):
        self.assertIsNone(appinfo.read_info(os.path.join(self.dir, "nope.ipa"), 100))

    # EOCD pre-check: must refuse before zipfile.ZipFile is ever called --
    def test_patch_target_is_used(self):
        # Control: a good archive does reach ZipFile, so the mock below is effective.
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with mock.patch.object(appinfo.zipfile, "ZipFile", side_effect=RuntimeError) as zf:
            self.assertIsNone(self.read(p))
        zf.assert_called_once()

    def test_forged_eocd_ffff_entries(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        pos = self.eocd_pos(p)
        self.patch_bytes(p, pos + 8, struct.pack("<HH", 0xFFFF, 0xFFFF))
        self.assertIsNone(self.read_no_zipfile(p))

    def test_forged_eocd_ffff_total_only(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        pos = self.eocd_pos(p)
        self.patch_bytes(p, pos + 10, struct.pack("<H", 0xFFFF))
        self.assertIsNone(self.read_no_zipfile(p))

    def test_forged_eocd_cd_size_and_offset(self):
        for off in (12, 16):
            p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
            pos = self.eocd_pos(p)
            self.patch_bytes(p, pos + off, struct.pack("<L", 0xFFFFFFFF))
            self.assertIsNone(self.read_no_zipfile(p), off)

    def test_zip64_locator(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with open(p, "rb") as f:
            raw = f.read()
        pos = raw.rfind(b"PK\x05\x06")
        locator = b"PK\x06\x07" + struct.pack("<LQL", 0, 0, 1)
        with open(p, "wb") as f:
            f.write(raw[:pos] + locator + raw[pos:])
        self.assertIsNone(self.read_no_zipfile(p))

    def test_real_zip64_archive(self):
        p = self.path()
        with zipfile.ZipFile(p, "w") as zf:
            with zf.open("Payload/A.app/Info.plist", "w", force_zip64=True) as fh:
                fh.write(xml(BASE))
        # A zip64 extra on one entry keeps a plain end record; the archive stays readable.
        self.assertEqual(self.read(p), EXPECTED)

    def test_too_many_entries(self):
        entries = {"Payload/A.app/Info.plist": xml(BASE)}
        for i in range(10):
            entries["Payload/A.app/f%d" % i] = b"x"
        p = self.zip_bytes(entries)
        self.assertIsNone(self.read_no_zipfile(p, max_entries=10))
        self.assertIsNotNone(self.read(p, max_entries=11))

    def test_forged_low_entry_count(self):
        # zipfile ignores the claimed count and parses all cd_size bytes: the real count must be bounded.
        entries = {"Payload/A.app/Info.plist": xml(BASE)}
        for i in range(3000):
            entries["Payload/A.app/f%d" % i] = b"x"
        p = self.zip_bytes(entries)
        pos = self.eocd_pos(p)
        self.patch_bytes(p, pos + 8, struct.pack("<HH", 1, 1))
        self.assertIsNone(self.read_no_zipfile(p, max_entries=10))
        # Even under a generous limit, a count that disagrees with the records is refused.
        self.assertIsNone(self.read_no_zipfile(p, max_entries=200000))

    def test_entry_count_at_limit(self):
        entries = {"Payload/A.app/Info.plist": xml(BASE)}
        for i in range(49):
            entries["Payload/A.app/f%d" % i] = b"x"
        p = self.zip_bytes(entries)
        self.assertEqual(self.read(p, max_entries=50), EXPECTED)
        self.assertIsNone(self.read_no_zipfile(p, max_entries=49))

    def test_prepended_data_refused(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with open(p, "rb") as f:
            raw = f.read()
        with open(p, "wb") as f:
            f.write(b"\0" * 64 + raw)
        self.assertIsNone(self.read_no_zipfile(p))

    def test_garbage_in_central_directory(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with open(p, "rb") as f:
            raw = f.read()
        cen = raw.rfind(b"PK\x01\x02")
        self.patch_bytes(p, cen, b"XXXX")
        self.assertIsNone(self.read_no_zipfile(p))

    def test_central_directory_over_32mib(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        pos = self.eocd_pos(p)
        self.patch_bytes(p, pos + 12, struct.pack("<L", 32 * MIB + 1))
        self.assertIsNone(self.read_no_zipfile(p))

    def test_no_eocd(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE)})
        with open(p, "rb") as f:
            raw = f.read()
        pos = raw.rfind(b"PK\x05\x06")
        with open(p, "wb") as f:
            f.write(raw[:pos])
        self.assertIsNone(self.read_no_zipfile(p))

    def test_comment_kept_working(self):
        p = self.path()
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("Payload/A.app/Info.plist", xml(BASE))
            zf.comment = b"c" * 0xFFFF
        self.assertEqual(self.read(p), EXPECTED)

    def test_never_extracts_or_reads_binary(self):
        p = self.zip_bytes({"Payload/A.app/Info.plist": xml(BASE), "Payload/A.app/A": b"\0" * 1000})
        opened = []
        real_open = zipfile.ZipFile.open

        def spy(zf, name, *a, **kw):
            opened.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
            return real_open(zf, name, *a, **kw)

        with mock.patch.object(zipfile.ZipFile, "open", spy), \
                mock.patch.object(zipfile.ZipFile, "extract", side_effect=AssertionError), \
                mock.patch.object(zipfile.ZipFile, "extractall", side_effect=AssertionError):
            self.assertEqual(self.read(p), EXPECTED)
        self.assertEqual(opened, ["Payload/A.app/Info.plist"])
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(["app1.ipa"]))


if __name__ == "__main__":
    unittest.main()
