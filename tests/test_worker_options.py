"""Tests for patch options, plist checks and the worker's command and status."""

import os
import plistlib
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from common import jobqueue as jq
from common import options as opt
from common import plistcheck as pc
from worker import safety


def make_ipa(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Payload/Test.app/Info.plist", b"<plist/>")
        zf.writestr("Payload/Test.app/Test", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
    return path


def xml_plist(d):
    return plistlib.dumps(d, fmt=plistlib.FMT_XML)


class OptionsConstantsTest(unittest.TestCase):
    def test_advanced_toggles_separate(self):
        self.assertEqual(opt.ADVANCED_TOGGLES,
                         {"ignore_encrypted": ("--ignore-encrypted", "Ignore encryption check")})
        self.assertNotIn("ignore_encrypted", opt.TOGGLES)
        self.assertNotIn("compress", opt.TOGGLES)

    def test_cyan_allow_list_unchanged(self):
        self.assertEqual(safety._CYAN_TOGGLE_KEYS, set(opt.TOGGLES))
        self.assertNotIn("ignore_encrypted", safety._CYAN_TOGGLE_KEYS)
        self.assertNotIn("compress", safety._CYAN_TOGGLE_KEYS)

    def test_codes(self):
        self.assertEqual(opt.SHORT, {
            "e": "remove_extensions", "g": "remove_encrypted", "w": "no_watch",
            "s": "fakesign", "q": "thin", "u": "remove_supported_devices",
            "d": "enable_documents", "i": "ignore_encrypted",
            "p": "promotion", "gm": "game_mode", "fs": "full_screen", "lg": "no_liquid_glass"})
        self.assertEqual(opt.VALUE_CODES, {"n": "name", "v": "version", "b": "bundle_id",
                                           "m": "min_os"})
        for key in opt.SHORT.values():
            self.assertTrue(key in opt.TOGGLES or key in opt.ADVANCED_TOGGLES
                            or key in opt.PLIST_TOGGLES)
        self.assertEqual(set(opt.VALUE_CODES.values()), set(opt.VALUES))
        self.assertEqual(opt.COMPRESS_CHOICES, (0, 1, 6, 9))
        self.assertEqual(opt.COMPRESS_DEFAULT, 6)


class PlistTogglesTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(opt.PLIST_TOGGLES, {
            "promotion": ("CADisableMinimumFrameDurationOnPhone", True, "120 Hz (ProMotion)"),
            "game_mode": ("GCSupportsGameMode", True, "Game Mode"),
            "full_screen": ("UIRequiresFullScreen", True, "iPad full screen"),
            "no_liquid_glass": ("UIDesignRequiresCompatibility", True, "Liquid Glass off")})
        self.assertEqual(list(opt.PLIST_SHORT.values()), list(opt.PLIST_TOGGLES))
        for code, key in opt.PLIST_SHORT.items():
            self.assertEqual(opt.SHORT[code], key)
            self.assertNotIn(key, opt.TOGGLES)
            self.assertNotIn(key, safety._CYAN_TOGGLE_KEYS)

    def test_callbacks_fit(self):
        # "<6 hex tag>:t:<code>:<0|1>" stays well under Telegram's 64 bytes and the ui grammar.
        import re
        for code in opt.SHORT:
            self.assertRegex(code, r"^[0-9a-z]{1,4}$")
            self.assertLessEqual(len(f"abcdef:t:{code}:1".encode()), 64)
            self.assertIsNotNone(re.fullmatch(r"[0-9a-z]{1,4}", code))

    def test_clean_only_true(self):
        for key in opt.PLIST_TOGGLES:
            self.assertEqual(opt.clean_options({key: True}), {key: True})
            for v in (1, "true", False, None, [True], "1"):
                self.assertNotIn(key, opt.clean_options({key: v}), (key, v))

    def test_no_cyan_flags(self):
        all_on = {k: True for k in opt.PLIST_TOGGLES}
        self.assertEqual(opt.option_args(all_on), ["-c", "6"])
        self.assertEqual(opt.option_args({**all_on, "fakesign": True}), ["-s", "-c", "6"])

    def test_plist_keys(self):
        self.assertEqual(opt.plist_keys({}), {})
        self.assertEqual(opt.plist_keys({"promotion": True, "game_mode": True, "thin": True}),
                         {"CADisableMinimumFrameDurationOnPhone": True, "GCSupportsGameMode": True})
        self.assertEqual(opt.plist_keys({"full_screen": "yes", "no_liquid_glass": True}),
                         {"UIDesignRequiresCompatibility": True})

    def test_labels(self):
        self.assertEqual(opt.change_labels({"no_liquid_glass": True, "promotion": True,
                                            "fakesign": True, "compress": 1}),
                         ["Fake-sign", "120 Hz (ProMotion)", "Liquid Glass off", "Compression 1"])
        self.assertIn("Game Mode", opt.describe({"game_mode": True}))


class CleanOptionsTest(unittest.TestCase):
    def test_ignore_encrypted_only_true(self):
        self.assertEqual(opt.clean_options({"ignore_encrypted": True}), {"ignore_encrypted": True})
        for v in (1, "true", "yes", False, None, [True]):
            self.assertNotIn("ignore_encrypted", opt.clean_options({"ignore_encrypted": v}))

    def test_compress(self):
        for c in (0, 1, 5, 9):
            self.assertEqual(opt.clean_options({"compress": c}), {"compress": c})
        for c in (6, -1, 10, True, False, "9", 9.0, None):
            self.assertNotIn("compress", opt.clean_options({"compress": c}))

    def test_remove_extensions_drops_remove_encrypted(self):
        out = opt.clean_options({"remove_extensions": True, "remove_encrypted": True})
        self.assertEqual(out, {"remove_extensions": True})
        out = opt.clean_options({"remove_encrypted": True})
        self.assertEqual(out, {"remove_encrypted": True})

    def test_existing_behaviour(self):
        out = opt.clean_options({"fakesign": True, "thin": "yes", "name": " App ",
                                 "version": "-1", "evil": 1})
        self.assertEqual(out, {"fakesign": True, "name": "App"})
        self.assertEqual(opt.clean_options("nope"), {})


class OptionArgsTest(unittest.TestCase):
    def test_order(self):
        args = opt.option_args({
            "enable_documents": True, "fakesign": True, "no_watch": True,
            "min_os": "14.0", "name": "My App", "ignore_encrypted": True, "compress": 9})
        self.assertEqual(args, ["-w", "-s", "-d", "-n", "My App", "-m", "14.0",
                                "--ignore-encrypted", "-c", "9"])

    def test_default_compress(self):
        self.assertEqual(opt.option_args({}), ["-c", "6"])
        self.assertEqual(opt.option_args({"compress": 6}), ["-c", "6"])
        self.assertEqual(opt.option_args({"compress": 0}), ["-c", "0"])

    def test_separate_items(self):
        args = opt.option_args({"name": "A B", "bundle_id": "com.x.y"})
        self.assertIn("A B", args)
        self.assertIn("com.x.y", args)
        self.assertNotIn("-n A B", args)
        for a in args:
            self.assertIsInstance(a, str)

    def test_no_ignore_unless_true(self):
        self.assertNotIn("--ignore-encrypted", opt.option_args({"ignore_encrypted": "yes"}))


class ExplainTest(unittest.TestCase):
    def test_valid_is_none(self):
        for key, value in (("name", "App"), ("version", "1.2"), ("bundle_id", "com.a.b"),
                           ("min_os", "15.4.1")):
            self.assertIsNone(opt.explain(key, value))

    def test_name(self):
        self.assertEqual(opt.explain("name", "   "), "it's empty")
        self.assertEqual(opt.explain("name", ""), "it's empty")
        self.assertEqual(opt.explain("name", "-o x"), "it can't start with a dash")
        self.assertEqual(opt.explain("name", "x" * 65), "it's longer than 64 characters")
        self.assertEqual(opt.explain("name", "a\x07b"), "it contains control characters")

    def test_version(self):
        self.assertEqual(opt.explain("version", "-1"),
                         "use only letters, digits, dots and dashes, starting with a letter or "
                         "digit (max 32)")

    def test_bundle_id(self):
        self.assertEqual(opt.explain("bundle_id", "com..x"),
                         "it can't contain '..' or end with a dot")
        self.assertEqual(opt.explain("bundle_id", "com.x."),
                         "it can't contain '..' or end with a dot")
        self.assertEqual(opt.explain("bundle_id", "com/x"),
                         "use only letters, digits, dots and dashes (max 155)")

    def test_min_os(self):
        self.assertEqual(opt.explain("min_os", "fifteen"), "use a version like 14.0 or 15.4.1")

    def test_agrees_with_validate(self):
        samples = ["", " ", "a", "-a", "1.0", "x" * 70, "a\nb", "com..x", "15.0; rm", "é"]
        for key in opt.VALUES:
            for s in samples:
                valid = opt.validate_value(key, s) is not None
                self.assertEqual(opt.explain(key, s) is None, valid, (key, s))


class ChangeLabelsTest(unittest.TestCase):
    def test_order(self):
        labels = opt.change_labels({
            "ignore_encrypted": True, "compress": 1, "fakesign": True, "no_watch": True,
            "min_os": "14.0", "bundle_id": "com.a", "version": "2", "name": "<b>X</b>"})
        self.assertEqual(labels, [
            "Name → <b>X</b>", "Version → 2", "Bundle ID → com.a",
            "Min iOS → 14.0", "Remove watch app", "Fake-sign", "Compression 1",
            "Ignore encryption check"])

    def test_empty_and_default_compress(self):
        self.assertEqual(opt.change_labels({}), [])
        self.assertEqual(opt.change_labels({"compress": 6}), [])

    def test_describe_still_works(self):
        self.assertEqual(opt.describe({}), "no changes selected")
        self.assertIn("Fake-sign", opt.describe({"fakesign": True}))


class PlistCheckTest(unittest.TestCase):
    def test_xml_and_binary(self):
        d = {"a": 1, "b": {"c": [1, "x"]}}
        self.assertEqual(pc.load_plist_dict(xml_plist(d)), d)
        self.assertEqual(pc.load_plist_dict(plistlib.dumps(d, fmt=plistlib.FMT_BINARY)), d)

    def test_too_big(self):
        data = xml_plist({"a": "x" * pc.MAX_PLIST_BYTES})
        with self.assertRaises(pc.PlistError) as cm:
            pc.load_plist_dict(data)
        self.assertEqual(str(cm.exception), "it's over 256 KB")
        self.assertTrue(issubclass(pc.PlistError, ValueError))

    def test_max_bytes_param(self):
        data = xml_plist({"a": "x" * 2000})
        pc.load_plist_dict(data)
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(data, max_bytes=1000)

    def test_entities_refused(self):
        bomb = (b'<?xml version="1.0"?>\n<!DOCTYPE plist [<!ENTITY a "aaaa">]>\n'
                b'<plist version="1.0"><dict><key>k</key><string>&a;</string></dict></plist>')
        with self.assertRaises(pc.PlistError) as cm:
            pc.load_plist_dict(bomb)
        self.assertEqual(str(cm.exception), "it isn't a valid plist")
        subset = (b'<?xml version="1.0"?>\n<!DOCTYPE plist [ ]>\n'
                  b'<plist version="1.0"><dict/></plist>')
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(subset)

    def test_normal_doctype_ok(self):
        data = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
                b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                b'<plist version="1.0"><dict><key>k</key><true/></dict></plist>')
        self.assertEqual(pc.load_plist_dict(data), {"k": True})

    def test_utf16_refused(self):
        data = xml_plist({"a": 1}).decode().encode("utf-16")
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(data)

    def test_garbage(self):
        for data in (b"", b"hello", b"<plist><dict><key>a</key>", b"bplist00garbage", "str"):
            with self.assertRaises(pc.PlistError) as cm:
                pc.load_plist_dict(data)
            self.assertEqual(str(cm.exception), "it isn't a valid plist")

    def test_deep_xml_recursion(self):
        data = (b"<plist>" + b"<array>" * 50000 + b"</array>" * 50000 + b"</plist>")
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(data, max_bytes=len(data))

    def test_root_must_be_dict(self):
        for v in ([1, 2], "x", 3):
            with self.assertRaises(pc.PlistError) as cm:
                pc.load_plist_dict(xml_plist(v))
            self.assertEqual(str(cm.exception), "the top level must be a dictionary")

    def test_too_many_keys(self):
        data = xml_plist({f"k{i}": i for i in range(513)})
        with self.assertRaises(pc.PlistError) as cm:
            pc.load_plist_dict(data)
        self.assertEqual(str(cm.exception), "it has too many keys")
        self.assertEqual(len(pc.load_plist_dict(data, max_keys=513)), 513)

    def test_depth(self):
        d = {}
        cur = d
        for _ in range(7):  # root + 7 nested = depth 8
            cur["x"] = {}
            cur = cur["x"]
        pc.load_plist_dict(xml_plist(d))
        cur["x"] = [1]
        with self.assertRaises(pc.PlistError) as cm:
            pc.load_plist_dict(xml_plist(d))
        self.assertEqual(str(cm.exception), "it's nested too deeply")
        pc.load_plist_dict(xml_plist(d), max_depth=9)

    def test_shared_refs_and_depth(self):
        leaf = [[[[[[[1]]]]]]]  # 7 levels
        d = {"a": leaf, "b": {"c": leaf}}
        data = plistlib.dumps(d, fmt=plistlib.FMT_BINARY)
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(data)  # via "b" it is 9 deep
        pc.load_plist_dict(data, max_depth=9)

    def test_binary_fanout_bomb(self):
        # A binary plist may reference one object many times; expanding it must be refused.
        big = "x" * 1000
        level = [big] * 50
        for _ in range(4):
            level = [level] * 50
        data = plistlib.dumps({"a": level}, fmt=plistlib.FMT_BINARY)
        self.assertLess(len(data), pc.MAX_PLIST_BYTES)
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(data)

    def test_non_str_keys(self):
        # Binary plists can hold non-string dict keys.
        good = plistlib.dumps({"k": 1}, fmt=plistlib.FMT_BINARY)
        bad = good.replace(b"\x51k", b"\x10\x07", 1)  # ascii "k" -> int 7
        with self.assertRaises(pc.PlistError):
            pc.load_plist_dict(bad)

    def test_canonical_xml(self):
        out = pc.canonical_xml({"b": 1, "a": {"d": 2, "c": 3}})
        self.assertTrue(out.startswith(b"<?xml"))
        self.assertLess(out.index(b"<key>a</key>"), out.index(b"<key>b</key>"))
        self.assertLess(out.index(b"<key>c</key>"), out.index(b"<key>d</key>"))
        self.assertEqual(pc.load_plist_dict(out), {"a": {"c": 3, "d": 2}, "b": 1})


class SafetyPlistTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def write(self, name, data):
        p = os.path.join(self.d, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_good(self):
        self.assertIsNone(safety.check_plist(self.write("merge.plist", xml_plist({"a": 1}))))

    def test_bad(self):
        p = self.write("merge.plist", xml_plist([1]))
        with self.assertRaises(safety.UnsafeInput) as cm:
            safety.check_plist(p)
        self.assertEqual(str(cm.exception), "merge.plist: the top level must be a dictionary")

    def test_too_big(self):
        p = self.write("app.entitlements", b"<plist>" + b" " * pc.MAX_PLIST_BYTES + b"</plist>")
        with self.assertRaises(safety.UnsafeInput) as cm:
            safety.check_plist(p)
        self.assertEqual(str(cm.exception), "app.entitlements: it's over 256 KB")


class _WorkerBase(unittest.TestCase):
    def setUp(self):
        from worker import run
        self.run = run
        self.root = tempfile.mkdtemp()
        self._saved = (run.JOBS_DIR, run.CYAN, run.TIMEOUT, run.TICK, run.PROGRESS_EVERY,
                       run.SCAN_EVERY)
        run.JOBS_DIR = self.root
        run.TIMEOUT = 60  # other tests shorten it
        run.TICK = 0.1

    def tearDown(self):
        (self.run.JOBS_DIR, self.run.CYAN, self.run.TIMEOUT, self.run.TICK,
         self.run.PROGRESS_EVERY, self.run.SCAN_EVERY) = self._saved

    def job(self, **spec):
        job = jq.create(self.root, 1, 1)
        make_ipa(job.p("in", "app.ipa"))
        job.spec.update(ipa="app.ipa", **spec)
        job.save_spec()
        return job

    def put(self, job, name, data):
        with open(job.p("in", name), "wb") as f:
            f.write(data)


class WorkerCommandTest(_WorkerBase):
    def test_plist_and_entitlements(self):
        job = self.job(plist="merge.plist", entitlements="app.entitlements",
                       options={"fakesign": True, "ignore_encrypted": True})
        self.put(job, "merge.plist", xml_plist({"A": 1}))
        self.put(job, "app.entitlements", xml_plist({"get-task-allow": True}))
        self.put(job, "icon.png", b"\x89PNG")
        job.spec["icon"] = "icon.png"
        cmd = self.run.build_command(job)
        k = cmd.index("-k")
        l_ = cmd.index("-l")
        x = cmd.index("-x")
        self.assertEqual(cmd[l_ + 1], job.p("in", "merge.plist"))
        self.assertEqual(cmd[x + 1], job.p("in", "app.entitlements"))
        self.assertTrue(k < l_ < x < cmd.index("-s"))
        self.assertEqual(cmd[-3:], ["--ignore-encrypted", "-c", "6"])

    def test_no_plist(self):
        cmd = self.run.build_command(self.job(plist=None, entitlements=""))
        self.assertNotIn("-l", cmd)
        self.assertNotIn("-x", cmd)

    def test_bad_names(self):
        for key, value in (("plist", "other.plist"), ("plist", "../merge.plist"),
                           ("entitlements", "merge.plist"), ("entitlements", "x.entitlements"),
                           ("plist", 5)):
            job = self.job(**{key: value})
            with self.assertRaises(self.run.JobError) as cm:
                self.run.build_command(job)
            self.assertEqual(str(cm.exception), "bad input file name")

    def test_missing_plist(self):
        with self.assertRaises(self.run.JobError):
            self.run.build_command(self.job(plist="merge.plist"))

    def test_unsafe_plist_rejected(self):
        job = self.job(entitlements="app.entitlements")
        self.put(job, "app.entitlements", b"not a plist")
        with self.assertRaises(safety.UnsafeInput):
            self.run.build_command(job)
        self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["reason"], "rejected")
        self.assertIn("app.entitlements: it isn't a valid plist", job.status["log"])


class WorkerGamePlistTest(_WorkerBase):
    def plist_arg(self, cmd):
        self.assertEqual(cmd.count("-l"), 1)
        return cmd[cmd.index("-l") + 1]

    def test_toggles_only(self):
        job = self.job(options={"promotion": True, "game_mode": True})
        path = self.plist_arg(self.run.build_command(job))
        self.assertEqual(path, job.p("tmp", "game-merge.plist"))
        with open(path, "rb") as f:
            self.assertEqual(plistlib.loads(f.read()), {
                "CADisableMinimumFrameDurationOnPhone": True, "GCSupportsGameMode": True})

    def test_user_plist_wins(self):
        job = self.job(plist="merge.plist", options={"promotion": True, "full_screen": True})
        self.put(job, "merge.plist", plistlib.dumps(
            {"UIRequiresFullScreen": False, "A": "b"}, fmt=plistlib.FMT_BINARY))
        cmd = self.run.build_command(job)
        path = self.plist_arg(cmd)
        self.assertEqual(path, job.p("tmp", "game-merge.plist"))
        self.assertNotIn(job.p("in", "merge.plist"), cmd)
        with open(path, "rb") as f:
            data = f.read()
        self.assertTrue(data.startswith(b"bplist00"))
        self.assertEqual(plistlib.loads(data), {
            "CADisableMinimumFrameDurationOnPhone": True, "UIRequiresFullScreen": False, "A": "b"})
        self.assertEqual(cmd[-2:], ["-c", "6"])

    def test_user_plist_near_the_key_limit(self):
        # 510 keys pass check_plist on their own; three game keys on top must not fail the job.
        user = {f"K{n:03d}": n for n in range(510)}
        job = self.job(plist="merge.plist",
                       options={"promotion": True, "game_mode": True, "full_screen": True})
        self.put(job, "merge.plist", plistlib.dumps(user, fmt=plistlib.FMT_BINARY))
        path = self.plist_arg(self.run.build_command(job))
        with open(path, "rb") as f:
            merged = plistlib.loads(f.read())
        self.assertEqual(len(merged), 513)
        self.assertEqual(merged["K509"], 509)
        self.assertIs(merged["GCSupportsGameMode"], True)

    def test_compact_binary_user_plist_stays_small(self):
        # 20 KB as a binary plist, far over 256 KB once written as indented XML.
        user = {"A": ["x"] * 20000}
        raw = plistlib.dumps(user, fmt=plistlib.FMT_BINARY)
        self.assertLess(len(raw), pc.MAX_PLIST_BYTES)
        self.assertGreater(len(plistlib.dumps(user, fmt=plistlib.FMT_XML)), pc.MAX_PLIST_BYTES)
        job = self.job(plist="merge.plist", options={"game_mode": True})
        self.put(job, "merge.plist", raw)
        path = self.plist_arg(self.run.build_command(job))
        with open(path, "rb") as f:
            data = f.read()
        self.assertLess(len(data), pc.MAX_PLIST_BYTES)
        self.assertEqual(plistlib.loads(data), {"A": ["x"] * 20000, "GCSupportsGameMode": True})

    def test_uid_in_user_plist_survives(self):
        job = self.job(plist="merge.plist", options={"game_mode": True})
        self.put(job, "merge.plist", plistlib.dumps({"U": plistlib.UID(7)}, fmt=plistlib.FMT_BINARY))
        path = self.plist_arg(self.run.build_command(job))
        with open(path, "rb") as f:
            self.assertEqual(plistlib.loads(f.read()),
                             {"U": plistlib.UID(7), "GCSupportsGameMode": True})

    def test_no_toggles_keeps_user_plist(self):
        job = self.job(plist="merge.plist", options={"fakesign": True})
        self.put(job, "merge.plist", xml_plist({"A": 1}))
        cmd = self.run.build_command(job)
        self.assertEqual(self.plist_arg(cmd), job.p("in", "merge.plist"))
        self.assertFalse(os.path.exists(job.p("tmp", "game-merge.plist")))

    def test_bad_user_plist_still_rejected(self):
        job = self.job(plist="merge.plist", options={"game_mode": True})
        self.put(job, "merge.plist", b"not a plist")
        with self.assertRaises(safety.UnsafeInput):
            self.run.build_command(job)


class WorkerStatusTest(_WorkerBase):
    def run_with(self, outcome, tail, write_out=False, timings=None):
        job = self.job()

        def fake(j, cmd, started=None, tm=None, seen=None, report=None):
            self.assertIsInstance(report, safety.ZipReport)
            j.set_status(jq.RUNNING, started=started, stage="patch",
                         progress={"done": 1, "item": "Tweak.dylib"})
            if write_out:
                with open(j.p("out", "patched.ipa"), "wb") as f:
                    f.write(b"ipa!")
            if tm is not None and timings:
                tm.update(timings)
            return outcome, list(tail)

        t0 = time.time()
        with mock.patch.object(self.run, "run_tool", fake):
            self.run.process(job)
        job.reload()
        self.assertNotIn("progress", job.status)
        self.assertNotIn("stage", job.status)
        self.assertIsInstance(job.status["started"], float)
        self.assertGreaterEqual(job.status["started"], t0 - 1)
        self.assertGreaterEqual(job.status["finished"], job.status["started"])
        return job

    def run_tweak(self, files, tail):
        """A job with tweak files whose (faked) cyan run printed `tail` and produced an .ipa."""
        job = self.job()
        for name in files:  # real headers, so the safety checks pass and the faked cyan run is reached
            self.put(job, name, b"!<arch>\n" if name.lower().endswith(".deb") else b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        job.spec["files"] = list(files)
        job.save_spec()

        def fake(j, cmd, started=None, tm=None, seen=None, report=None):
            with open(j.p("out", "patched.ipa"), "wb") as f:
                f.write(b"ipa!")
            return "ok", list(tail)

        with mock.patch.object(self.run, "run_tool", fake):
            self.run.process(job)
        job.reload()
        return job

    def test_nothing_injected_from_a_deb_fails(self):
        # The real failure: tar could not unpack data.tar.lzma, cyan said "extracted" and went on.
        job = self.run_tweak(["igg.deb"], ["[*] extracting ipa..", "[*] extracted ipa",
                                           "tar (child): xz: Cannot exec: No such file or directory",
                                           "[*] extracted igg.deb",
                                           "[*] generating ipa with compression level 6..",
                                           "[*] generated ipa at /jobs/x/out/patched.ipa"])
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["reason"], "nothing_injected")
        self.assertEqual(job.status["error"], "no tweak was injected")
        self.assertFalse(os.path.exists(job.p("out", "patched.ipa")))

    def test_injected_tweak_is_done(self):
        for line in ("[*] injected DebTweak.dylib", "[*] auto-injected CydiaSubstrate.framework",
                     "[?] DebTweak.dylib already existed, replacing"):
            job = self.run_tweak(["t.deb"], ["[*] extracted t.deb", line, "[*] generated ipa at x"])
            self.assertEqual(job.state, jq.DONE, line)

    def test_dylib_not_injected_fails(self):
        job = self.run_tweak(["a.dylib"], ["[*] generated ipa at x"])
        self.assertEqual(job.status["reason"], "nothing_injected")

    def test_no_tweaks_means_no_injection_needed(self):
        job = self.run_tweak([], ["[*] changed name to \"X\"", "[*] generated ipa at x"])
        self.assertEqual(job.state, jq.DONE)

    def test_expects_injection(self):
        self.assertTrue(self.run.expects_injection({"files": ["A.DEB"]}))
        self.assertTrue(self.run.expects_injection({"files": ["x.zip", "b.dylib"]}))
        self.assertFalse(self.run.expects_injection({"files": ["bundles.zip"]}))
        self.assertFalse(self.run.expects_injection({}))
        self.assertFalse(self.run.injected_any(["[?] injected nothing", "x [*] injected y"]))

    def test_warnings_on_done(self):
        # The fake output is not a zip: the check finds nothing and the job is still DONE.
        job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.status["warnings"], [])

    def test_warnings_from_a_real_output(self):
        from tests.test_preflight import ARM64E_SUB, fat_macho, lc_dylib, lc_rpath, make_app_ipa, thin_macho
        main = thin_macho([lc_dylib("@rpath/Tweak.dylib"), lc_rpath("@executable_path/Frameworks")],
                          filetype=2)
        tweak = fat_macho([thin_macho([lc_dylib("@rpath/Missing.framework/Missing")]),
                           thin_macho(subtype=ARM64E_SUB)])
        for thin in (False, True):
            job = self.job(options={"thin": True} if thin else {})

            def fake(j, cmd, started=None, tm=None, seen=None, report=None):
                make_app_ipa(j.p("out", "patched.ipa"), {"Test": main, "Frameworks/Tweak.dylib": tweak})
                return "ok", ["[?] Tweak.dylib already existed, replacing"]

            with mock.patch.object(self.run, "run_tool", fake), \
                    self.assertLogs("worker", "INFO") as logs:
                self.run.process(job)
            job.reload()
            self.assertEqual(job.state, jq.DONE)
            got = [w["code"] for w in job.status["warnings"]]
            want = ["missing_dep"] + ([] if thin else ["arm64e"]) + ["dup"]
            self.assertEqual(got, want, thin)
            line = [m for m in logs.output if f"job {job.id}: ok " in m]
            self.assertTrue(line[0].endswith(f"warnings={len(want)}"), line)
            text = "\n".join(logs.output)
            self.assertNotIn("Missing", text)  # counts only, never names
            self.assertNotIn("Tweak.dylib", text)

    def test_arm64e_only_tweak_flagged_with_thin_on(self):
        # cyan's Thin can't thin a binary with no arm64 slice; the check reads the output.
        from tests.test_preflight import ARM64E_SUB, lc_rpath, make_app_ipa, thin_macho
        main = thin_macho([lc_rpath("@executable_path/Frameworks")], filetype=2)
        job = self.job(options={"thin": True})

        def fake(j, cmd, started=None, tm=None, seen=None, report=None):
            make_app_ipa(j.p("out", "patched.ipa"),
                         {"Test": main, "Frameworks/E.dylib": thin_macho(subtype=ARM64E_SUB)})
            return "ok", []

        with mock.patch.object(self.run, "run_tool", fake):
            self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(job.status["warnings"], [{"code": "arm64e", "name": "Frameworks/E.dylib",
                                                   "detail": self.run.preflight.ARM64E_ONLY}])

    def test_check_never_fails_the_job(self):
        def boom(*a, **k):
            raise RuntimeError("x")

        with mock.patch.object(self.run.preflight, "scan", boom), \
                self.assertLogs("worker", "INFO") as logs:
            job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(job.status["warnings"], [])
        self.assertTrue(any(f"job {job.id}: checks skipped (RuntimeError)" in m for m in logs.output))

    def test_check_gets_thin_and_runs_before_done(self):
        calls = []

        def fake_scan(ipa, thin, replaced, limit):
            j = jq.Job(root=self.root, id=os.path.basename(os.path.dirname(os.path.dirname(ipa))))
            j.reload()
            self.assertNotEqual(j.state, jq.DONE)
            calls.append((thin, list(replaced), limit))
            return [{"code": "arm64e", "name": "Frameworks/A.dylib", "detail": ""}], False

        job = self.job(options={"thin": True})

        def fake(j, cmd, started=None, tm=None, seen=None, report=None):
            with open(j.p("out", "patched.ipa"), "wb") as f:
                f.write(b"ipa!")
            seen["replaced"] = ["A.dylib"]
            return "ok", []

        with mock.patch.object(self.run.preflight, "scan", fake_scan), \
                mock.patch.object(self.run, "run_tool", fake), \
                self.assertLogs("worker", "INFO") as logs:
            self.run.process(job)
        job.reload()
        self.assertEqual(calls, [(True, ["A.dylib"], self.run.CHECK_LIMIT)])
        self.assertEqual(job.status["warnings"][0]["code"], "arm64e")
        self.assertTrue(any(f"job {job.id}: checks incomplete" in m for m in logs.output))

    def test_no_warnings_unless_done(self):
        with mock.patch.object(self.run.preflight, "scan") as scan:
            for outcome in ("failed", "cancelled", "timeout"):
                with self.assertLogs("worker", "INFO") as logs:
                    job = self.run_with(outcome, ["[?] A already existed, replacing"], write_out=True)
                self.assertNotIn("warnings", job.status, outcome)
                self.assertFalse(any("warnings=" in m for m in logs.output), outcome)
        scan.assert_not_called()

    def test_done(self):
        job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(job.status["reason"], "ok")
        self.assertEqual(job.status["size"], 4)
        self.assertEqual(job.status["result"], "out/patched.ipa")
        self.assertEqual(job.status["log"], ["[*] done"])

    def test_thumbnail_made_before_done(self):
        calls = []

        def fake_thumb(ipa, dest, prefer_custom, limit):
            calls.append((ipa, dest, prefer_custom, limit))
            self.assertTrue(os.path.isfile(ipa))
            job = jq.Job(root=self.root, id=os.path.basename(os.path.dirname(os.path.dirname(dest))))
            job.reload()
            self.assertNotEqual(job.state, jq.DONE)  # in place before the bot can see DONE
            with open(dest, "wb") as f:
                f.write(b"jpg")
            return True, "ok"

        with mock.patch.object(self.run.thumb, "make_thumb", fake_thumb):
            job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(calls, [(job.p("out", "patched.ipa"), job.p("out", "thumb.jpg"), False,
                                  self.run.THUMB_LIMIT)])
        self.assertTrue(os.path.isfile(job.p("out", "thumb.jpg")))

    def test_thumbnail_never_fails_the_job(self):
        def boom(*a, **k):
            raise RuntimeError("x")

        for fake in (boom, lambda *a, **k: (False, "timeout")):
            with mock.patch.object(self.run.thumb, "make_thumb", fake):
                with self.assertLogs("worker", "INFO") as logs:
                    job = self.run_with("ok", ["[*] done"], write_out=True)
            self.assertEqual(job.state, jq.DONE)
            self.assertEqual(job.status["reason"], "ok")
            self.assertFalse(os.path.exists(job.p("out", "thumb.jpg")))
            self.assertTrue(any(f"job {job.id}: no thumbnail (" in m for m in logs.output))

    def test_real_thumbnail_path_on_a_fake_ipa(self):
        # The fake run writes b"ipa!" (not a zip): no thumbnail, still DONE.
        job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(sorted(os.listdir(job.p("out"))), ["patched.ipa"])

    def test_custom_icon_preferred(self):
        job = self.job(icon="icon.png")
        self.put(job, "icon.png", b"\x89PNG")
        seen = []

        def fake(j, cmd, started=None, tm=None, seen_=None, report=None):
            with open(j.p("out", "patched.ipa"), "wb") as f:
                f.write(b"ipa!")
            return "ok", []

        with mock.patch.object(self.run, "run_tool", fake), \
                mock.patch.object(self.run.thumb, "make_thumb",
                                  lambda ipa, dest, pc, limit: (seen.append(pc), (False, "x"))[1]):
            self.run.process(job)
        self.assertEqual(seen, [True])

    def test_no_thumbnail_when_failed(self):
        with mock.patch.object(self.run.thumb, "make_thumb") as mt:
            job = self.run_with("failed", ["[!] boom"], write_out=True)
        mt.assert_not_called()
        self.assertEqual(job.state, jq.FAILED)

    def test_ok_without_output(self):
        job = self.run_with("ok", [])
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["reason"], "failed")

    def test_failed_reasons(self):
        for outcome, tail, reason in (
                ("failed", ["[!] boom"], "failed"),
                ("failed", ["[!] Test.app is encrypted"], "encrypted"),
                ("timeout", [], "timeout"),
                ("too_big", [], "too_big"),
                ("ok", ["x is encrypted"], "encrypted")):
            job = self.run_with(outcome, tail)
            self.assertEqual(job.state, jq.FAILED)
            self.assertEqual(job.status["reason"], reason, outcome)
            self.assertIn("error", job.status)
            self.assertEqual(job.status["log"], tail)
            self.assertFalse(os.path.exists(job.p("in")))

    def test_cancelled(self):
        job = self.run_with("cancelled", [])
        self.assertEqual(job.state, jq.CANCELLED)
        self.assertEqual(job.status["reason"], "cancelled")

    def test_rejected(self):
        job = self.job()
        with zipfile.ZipFile(job.p("in", "app.ipa"), "w") as zf:
            zf.writestr("x", b"y")
        self.run.process(job)
        job.reload()
        self.assertNotIn("progress", job.status)
        self.assertEqual(job.status["reason"], "rejected")
        self.assertEqual(job.status["error"], "rejected before patching")
        self.assertIn("started", job.status)
        self.assertIn("finished", job.status)

    def test_recover(self):
        job = self.job()
        job.set_status(jq.RUNNING, started=123.5)
        other = self.job()
        other.set_status(jq.RUNNING)
        self.run.recover()
        job.reload()
        other.reload()
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["reason"], "restarted")
        self.assertEqual(job.status["started"], 123.5)
        self.assertIsInstance(job.status["finished"], float)
        self.assertEqual(other.status["reason"], "restarted")
        self.assertIsInstance(other.status["started"], float)

    def test_done_sizes_and_timings(self):
        with self.assertLogs("worker", "INFO") as logs:
            job = self.run_with("ok", ["[*] done"], write_out=True,
                                timings={"unpack": 1.2, "patch": 0.5, "pack": 3.0})
        self.assertEqual(set(job.status["timings"]), {"check", "unpack", "patch", "pack"})
        self.assertIsInstance(job.status["timings"]["check"], float)
        self.assertEqual(job.status["timings"]["pack"], 3.0)
        for key in ("in_mb", "unpacked_mb", "out_mb"):
            self.assertIsInstance(job.status[key], int, key)
        self.assertNotIn("stage", job.status)
        line = [m for m in logs.output if f"job {job.id}: ok " in m]
        self.assertEqual(len(line), 1)
        self.assertRegex(line[0], r"in_mb=\d+ unpacked_mb=\d+ out_mb=\d+ check=\d+\.\d "
                                  r"unpack=1\.2 patch=0\.5 pack=3\.0 total=\d+\.\d warnings=0$")

    def test_terminal_statuses_carry_sizes(self):
        for outcome, state in (("failed", jq.FAILED), ("cancelled", jq.CANCELLED)):
            job = self.run_with(outcome, [])
            self.assertEqual(job.state, state)
            self.assertIn("check", job.status["timings"])
            self.assertIsInstance(job.status["in_mb"], int)
            self.assertIsInstance(job.status["unpacked_mb"], int)
            self.assertNotIn("out_mb", job.status)

    def test_oom(self):
        job = self.run_with("oom", ["[*] extracting ipa.."])
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["reason"], "oom")
        self.assertEqual(job.status["error"], "stopped: ran out of memory (2 GB limit)")

    def test_rejected_has_no_unpacked_size(self):
        job = self.job()
        job.spec["ipa"] = "../x"
        job.save_spec()
        self.run.process(job)
        job.reload()
        self.assertEqual(job.status["reason"], "rejected")
        self.assertIn("check", job.status["timings"])
        self.assertNotIn("unpacked_mb", job.status)

    @unittest.skipUnless(os.name == "posix", "needs process groups")
    def test_real_tool_encrypted(self):
        script = os.path.join(self.root, "fake_cyan.py")
        with open(script, "w") as f:
            f.write("import sys\nprint('[!] Test.app is encrypted')\nsys.exit(1)\n")
        os.chmod(script, 0o755)
        self.run.CYAN = script
        with open(script, "r+") as f:
            body = f.read()
            f.seek(0)
            f.write(f"#!{sys.executable}\n" + body)
        job = self.job()
        self.run.process(job)
        job.reload()
        self.assertEqual(job.status["reason"], "encrypted")


# Real cyan output, as seen in the e2e CI log.
CYAN_LINES = [
    ("[*] extracting ipa..", "unpack"),
    ("[*] extracted ipa", "patch"),
    ("[*] injecting Tweak.dylib", "patch"),
    ("[*] generating ipa with compression level 6..", "pack"),
    ("[*] generated ipa at /jobs/x/out/patched.ipa", None),
    ("[*] deleting temporary directory..", None),
    ("[!] Test.app is encrypted", None),
    ("", None),
    ("Traceback (most recent call last):", None),
]

FAKE_CYAN = r"""
import os, sys, time
C, R = "\x1b[96m", "\x1b[0m"
def say(s):
    print(s)
    time.sleep(0.6)
say(f"{C}[*]{R} extracting ipa..")
say(f"[*] extracted ipa")
say(f"[*] injecting {C}1{R} file")
say(f"[*] generating ipa with compression level {C}6{R}..")
say("[*] generated ipa at out")
print("[*] deleting temporary directory..")
open(sys.argv[1], "wb").write(b"ipa!")
"""


# Real "[*] ..." lines from the e2e CI log, and the item each one names (None: not an injection).
INJECT_LINES = [
    ("[*] extracting ipa..", None),
    ("[*] extracted ipa", None),
    ("[*] extracted tweak.deb", None),
    ("[*] injected Tweak.dylib", "Tweak.dylib"),
    ("[*] auto-injected Cephei.framework", "Cephei.framework"),
    ("\x1b[96m[*]\x1b[0m injected \x1b[96mDebTweak.dylib\x1b[0m", "DebTweak.dylib"),
    ("  [*] Injected /var/jb/Library/MobileSubstrate/DynamicLibraries/X.dylib  ", "X.dylib"),
    ("[*] restored entitlements", None),
    ('[*] changed name to "Patched"', None),
    ("[*] fakesigned 3 item(s)", None),
    ("[*] updated app icon", None),
    ("[*] set plist keys: CFBundleURLTypes", None),
    ("[*] merged new entitlements", None),
    ("[*] injecting Tweak.dylib", None),
    ("[*] generating ipa with compression level 6..", None),
    ("[*] generated ipa at /jobs/x/out/patched.ipa", None),
    ("[*] deleting temporary directory..", None),
    ("[!] Test.app is encrypted", None),
    ("", None),
]


class ProgressMathTest(unittest.TestCase):
    def setUp(self):
        from worker import run
        self.run = run

    def test_pct(self):
        pct = self.run.pct
        self.assertEqual(pct(0, 100), 0)
        self.assertEqual(pct(42, 100), 42)
        self.assertEqual(pct(999, 1000), 99)
        self.assertEqual(pct(100, 100), 99)  # never 100 while running
        self.assertEqual(pct(5000, 100), 99)
        self.assertEqual(pct(-5, 100), 0)
        self.assertEqual(pct(1, 3), 33)
        for total in (0, -1):  # no division by zero
            self.assertEqual(pct(0, total), 0)
            self.assertEqual(pct(10, total), 99)
        for args in ((3, 7), (10 ** 12, 4 * 10 ** 12)):
            self.assertIsInstance(pct(*args), int)

    def test_pack_estimate(self):
        est = self.run.pack_estimate
        self.assertEqual(est({"compress": 0}, 5000, 300), 5000)
        for options in ({}, None, {"compress": 6}, {"compress": 1}, {"compress": 9},
                        {"compress": False}, {"compress": "0"}, "junk"):
            self.assertEqual(est(options, 5000, 300), 300, options)
        self.assertEqual(est({"compress": 0}, 0, 300), 0)
        self.assertEqual(est({}, 5000, 0), 0)


class InjectItemTest(unittest.TestCase):
    def setUp(self):
        from worker import run
        self.run = run

    def test_real_lines(self):
        for line, item in INJECT_LINES:
            self.assertEqual(self.run.injected_item(line), item, repr(line))

    def test_hostile_names(self):
        f = self.run.injected_item
        self.assertEqual(f("[*] injected evil\u202egnp.dylib"), "evilgnp.dylib")
        self.assertEqual(f("[*] injected a\u2066b\u2069c\u200bd\ufeff.dylib"), "abcd.dylib")
        self.assertEqual(f("[*] injected x\x00y\x07z\x1b.dylib"), "xyz.dylib")
        self.assertEqual(f("[*] injected bad\nname\r\t.dylib"), "bad name .dylib")
        self.assertEqual(f("[*] injected a\u2028b.dylib"), "a b.dylib")
        self.assertEqual(f("[*] injected ..\\..\\Windows\\Evil.dylib"), "Evil.dylib")
        self.assertEqual(f("[*] injected <b>&amp;</b>.dylib"), "b>.dylib")  # "/" is a path separator
        self.assertEqual(f("[*] injected \u202e\u202e"), "")
        self.assertEqual(f("[*] injected "), None)  # stripped to "[*] injected": no item, no count
        for name in (f("[*] injected " + "A" * 500 + ".dylib"),
                     f("[*] injected " + "\u00e9" * 200),
                     f("[*] auto-injected " + "x/" * 100 + "y" * 100)):
            self.assertLessEqual(len(name), 60)
            self.assertGreater(len(name), 0)
        for line, _ in INJECT_LINES:
            item = f(line)
            if item:
                self.assertFalse(any(ord(c) < 32 or 0x7f <= ord(c) < 0xa0 for c in item), item)
                self.assertNotIn("/", item)


class ScanSizesTest(unittest.TestCase):
    def test_per_top_folder(self):
        from worker import run
        root = tempfile.mkdtemp()
        for rel, size in (("tmp/a/b/c.bin", 300), ("tmp/d.bin", 200), ("out/x.ipa", 50),
                          ("in/app.ipa", 7), ("status.json", 3)):
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"x" * size)
        os.makedirs(os.path.join(root, "empty"))
        total, per = run.scan_sizes(root)
        self.assertEqual(total, 560)
        self.assertEqual(per, {"tmp": 500, "out": 50, "in": 7})
        self.assertEqual(total, jq.dir_size(root))
        total, _ = run.scan_sizes(root, stop_after=100)
        self.assertGreater(total, 100)
        self.assertEqual(run.scan_sizes(os.path.join(root, "missing")), (0, {}))

    @unittest.skipUnless(os.name == "posix", "symlinks")
    def test_no_symlinks(self):
        from worker import run
        root = tempfile.mkdtemp()
        other = tempfile.mkdtemp()
        with open(os.path.join(other, "big"), "wb") as f:
            f.write(b"x" * 1000)
        os.makedirs(os.path.join(root, "tmp"))
        os.symlink(other, os.path.join(root, "tmp", "link"))
        os.symlink(os.path.join(other, "big"), os.path.join(root, "tmp", "file"))
        self.assertEqual(run.scan_sizes(root), (0, {}))


class StatusReporterTest(unittest.TestCase):
    def setUp(self):
        from worker import run
        self.run = run
        self.writes = []
        self.now = 100.0
        self._saved = run.PROGRESS_EVERY
        run.PROGRESS_EVERY = 3.0
        test = self

        class FakeJob:
            def set_status(self, state, **extra):
                test.writes.append((test.now, state, extra))

        self.rep = run.StatusReporter(FakeJob(), 12.5, clock=lambda: self.now)

    def tearDown(self):
        self.run.PROGRESS_EVERY = self._saved

    def step(self, dt, stage, progress):
        self.now += dt
        return self.rep.update(stage, progress)

    def test_throttled(self):
        self.assertFalse(self.step(0, None, {}))  # still checking: nothing to write
        self.assertTrue(self.step(1, "unpack", {"pct": 0}))
        self.assertFalse(self.step(1, "unpack", {"pct": 10}))  # 1 s after the last write
        self.assertFalse(self.step(1, "unpack", {"pct": 20}))  # 2 s
        self.assertTrue(self.step(1, "unpack", {"pct": 30}))  # 3 s
        self.assertFalse(self.step(5, "unpack", {"pct": 30}))  # unchanged: no write
        self.assertTrue(self.step(0.1, "patch", {}))  # a stage change is written at once
        self.assertFalse(self.step(0.5, "patch", {"done": 1, "item": "A.dylib"}))
        self.assertTrue(self.step(2.5, "patch", {"done": 2, "item": "B.dylib"}))
        self.assertTrue(self.step(0.2, "pack", {"pct": 0}))
        self.assertFalse(self.step(2.9, "pack", {"pct": 50}))
        self.assertTrue(self.step(0.1, "pack", {"pct": 51}))
        self.assertEqual([(w[2]["stage"], w[2].get("progress")) for w in self.writes], [
            ("unpack", {"pct": 0}), ("unpack", {"pct": 30}), ("patch", None),
            ("patch", {"done": 2, "item": "B.dylib"}), ("pack", {"pct": 0}), ("pack", {"pct": 51})])
        for _, state, extra in self.writes:
            self.assertEqual(state, jq.RUNNING)
            self.assertEqual(extra["started"], 12.5)
        gaps = [t - pt for (t, _, e), (pt, _, pe) in zip(self.writes[1:], self.writes)
                if e["stage"] == pe["stage"]]  # progress-only writes
        self.assertEqual(len(gaps), 3)
        self.assertTrue(all(g >= 3.0 for g in gaps), gaps)

    def test_os_error_ignored(self):
        class Broken:
            def set_status(self, state, **extra):
                raise OSError("gone")

        rep = self.run.StatusReporter(Broken(), 1.0, clock=lambda: self.now)
        self.assertTrue(rep.update("unpack", {"pct": 5}))
        self.assertEqual(rep.stage, "unpack")

    def test_stage_writes_capped(self):
        for stage in ("unpack", "patch", "pack", "patch", "pack", "unpack"):
            self.step(10, stage, {})
        self.assertEqual(len(self.writes), 4)

    def test_progress_is_copied(self):
        progress = {"pct": 1}
        self.step(0, "unpack", progress)
        progress["pct"] = 2
        self.assertEqual(self.writes[-1][2]["progress"], {"pct": 1})


class StageTest(unittest.TestCase):
    def test_stage_of_real_lines(self):
        from worker import run
        for line, stage in CYAN_LINES:
            self.assertEqual(run.stage_of(line), stage, line)
        self.assertEqual(run.STAGES, ("check", "unpack", "patch", "pack"))

    def test_ansi_strip(self):
        from worker import run
        raw = "\x1b[96m[*]\x1b[0m generating ipa with compression level \x1b[96m3\x1b[0m.."
        clean = run.ANSI.sub("", raw)
        self.assertEqual(clean, "[*] generating ipa with compression level 3..")
        self.assertEqual(run.stage_of(clean), "pack")
        self.assertNotIn("\x1b", run.ANSI.sub("", "\x1b[1;31mred\x1b[m"))

    def test_timings(self):
        from worker import run
        t = run._timings({"unpack": 10.0, "patch": 12.34, "pack": 13.0, "generated": 15.06}, 20.0)
        self.assertEqual(t, {"unpack": 2.3, "patch": 0.7, "pack": 2.1})
        self.assertEqual(run._timings({"unpack": 1.0, "pack": 2.0}, 5.0), {"unpack": 1.0, "pack": 3.0})
        self.assertEqual(run._timings({}, 5.0), {})


def dedupe(items):
    """Consecutive repeats collapsed (progress-only writes repeat the stage)."""
    return [x for i, x in enumerate(items) if i == 0 or items[i - 1] != x]


PROGRESS_CYAN = r"""
import os, sys, time
C, R = "\x1b[96m", "\x1b[0m"
out = sys.argv[sys.argv.index("-o") + 1]
d = os.path.join(os.environ["TMPDIR"], "tmpabc", "Payload")
os.makedirs(d)
print(f"{C}[*]{R} extracting ipa..")
for i in range(4):
    time.sleep(0.6)
    with open(os.path.join(d, f"f{i}"), "wb") as f:
        f.write(b"\0" * 200_000)
time.sleep(0.6)
print("[*] extracted ipa")
print("[*] extracted tweak.deb")
time.sleep(0.6)
print(f"[*] injected {C}Tweak.dylib{R}")
time.sleep(0.6)
print("[*] auto-injected Cephei.\u202eframework")
time.sleep(0.8)
print("[*] fakesigned 3 item(s)")
print(f"[*] generating ipa with compression level {C}0{R}..")
for i in range(4):
    time.sleep(0.6)
    with open(out + ".tmp", "ab") as f:
        f.write(b"\0" * 200_000)
time.sleep(0.6)
os.replace(out + ".tmp", out)
print(f"[*] generated ipa at {out}")
print("[*] deleting temporary directory..")
"""


@unittest.skipUnless(os.name == "posix", "needs process groups")
class RealToolStageTest(_WorkerBase):
    def fake_cyan(self, body):
        script = os.path.join(self.root, "fake_cyan.py")
        with open(script, "w") as f:
            f.write(f"#!{sys.executable}\n" + body)
        os.chmod(script, 0o755)
        return script

    def test_injection_seen_beyond_the_log_tail(self):
        # More than LOG_TAIL lines after the injection line: it falls out of the tail, but the job
        # must still count as injected (review finding on PR #7).
        n = self.run.LOG_TAIL + 5
        script = self.fake_cyan(
            "import sys\n"
            "print('[*] extracting ipa..'); print('[*] extracted ipa')\n"
            "print('[*] injected Tweak.dylib')\n"
            f"for i in range({n}): print(f'[*] changed something {{i}}')\n"
            "print('[*] generated ipa at out')\n"
            "open(sys.argv[1], 'wb').write(b'ipa!')\n")
        job = self.job()
        self.put(job, "Tweak.dylib", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        job.spec["files"] = ["Tweak.dylib"]
        job.save_spec()
        out = job.p("out", "patched.ipa")
        real = self.run.build_command_report
        with mock.patch.object(self.run, "build_command_report",
                               lambda j: ([script, out], real(j)[1])):
            self.run.process(job)
        job.reload()
        self.assertFalse(any("injected" in line for line in job.status.get("log", [])),
                         "precondition: the injection line is no longer in the tail")
        self.assertEqual(job.state, jq.DONE, job.status)

    def test_replaced_seen_beyond_the_log_tail(self):
        n = self.run.LOG_TAIL + 5
        script = self.fake_cyan(
            "import sys\n"
            "print('[*] extracting ipa..'); print('[*] extracted ipa')\n"
            "print('[?] \\x1b[93mOld.dylib\\x1b[0m already existed, replacing')\n"
            "print('[?] Old.dylib already existed, replacing')\n"
            f"for i in range({n}): print(f'[*] changed something {{i}}')\n"
            "print('[*] generated ipa at out')\n"
            "open(sys.argv[1], 'wb').write(b'ipa!')\n")
        job = self.job()
        self.put(job, "Tweak.dylib", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        job.spec["files"] = ["Tweak.dylib"]
        job.save_spec()
        out = job.p("out", "patched.ipa")
        real = self.run.build_command_report
        with mock.patch.object(self.run, "build_command_report",
                               lambda j: ([script, out], real(j)[1])):
            self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.DONE, job.status)
        self.assertEqual(job.status["warnings"], [{"code": "dup", "name": "Old.dylib", "detail": ""}])

    def test_stages_and_timings(self):
        script = self.fake_cyan(FAKE_CYAN)
        job = self.job()
        out = job.p("out", "patched.ipa")
        seen = []
        real_set = jq.Job.set_status

        def spy(j, state, **extra):
            if state == jq.RUNNING:
                seen.append(extra.get("stage"))
                self.assertIsInstance(extra.get("started"), float)
            return real_set(j, state, **extra)

        timings = {}
        with mock.patch.object(jq.Job, "set_status", spy):
            outcome, tail = self.run.run_tool(job, [script, out], time.time(), timings)
        self.assertEqual(outcome, "ok")
        self.assertEqual(dedupe(seen), ["unpack", "patch", "pack"])
        self.assertEqual(set(timings), {"unpack", "patch", "pack"})
        for v in timings.values():
            self.assertGreaterEqual(v, 0.4)
        self.assertFalse(any("[96m" in line or "\x1b" in line for line in tail), tail)
        self.assertIn("[*] generating ipa with compression level 6..", tail)

    def test_process_writes_stage_sequence(self):
        self.run.CYAN = self.fake_cyan(FAKE_CYAN.replace("sys.argv[1]", "sys.argv[sys.argv.index('-o') + 1]"))
        job = self.job()
        seen = []
        real_set = jq.Job.set_status

        def spy(j, state, **extra):
            seen.append((state, extra.get("stage")))
            return real_set(j, state, **extra)

        with mock.patch.object(jq.Job, "set_status", spy):
            self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.DONE, job.status)
        self.assertEqual(dedupe(seen), [(jq.RUNNING, "check"), (jq.RUNNING, "unpack"),
                                        (jq.RUNNING, "patch"), (jq.RUNNING, "pack"), (jq.DONE, None)])
        self.assertEqual(set(job.status["timings"]), {"check", "unpack", "patch", "pack"})
        self.assertEqual(job.status["out_mb"], 0)

    def test_progress_written(self):
        self.run.PROGRESS_EVERY = 0.3
        self.run.SCAN_EVERY = 0.2
        script = self.fake_cyan(PROGRESS_CYAN)
        job = self.job(options={"compress": 0})
        writes = []
        real_set = jq.Job.set_status

        def spy(j, state, **extra):
            writes.append((time.monotonic(), state, extra))
            return real_set(j, state, **extra)

        # A big input next to app.ipa: unpack % must count the job's tmp/ only, not the whole job
        # folder (in production in/app.ipa alone is a good part of the unpacked size).
        with open(job.p("in", "big.bin"), "wb") as f:
            f.write(b"\0" * 600_000)
        report = safety.ZipReport(entries=4, unpacked=1_000_000)
        with mock.patch.object(jq.Job, "set_status", spy):
            outcome, _ = self.run.run_tool(job, [script, "-o", job.p("out", "patched.ipa")],
                                           time.time(), {}, report=report)
        self.assertEqual(outcome, "ok")
        for _, state, extra in writes:
            self.assertEqual(state, jq.RUNNING)
            self.assertEqual(set(extra) - {"progress"}, {"started", "stage"})
        stages = [e["stage"] for _, _, e in writes]
        self.assertEqual(dedupe(stages), ["unpack", "patch", "pack"])

        def pcts(stage):
            return [e["progress"]["pct"] for _, _, e in writes
                    if e["stage"] == stage and "progress" in e]

        for stage in ("unpack", "pack"):
            values = pcts(stage)
            self.assertGreaterEqual(len(set(values)), 3, (stage, values))
            self.assertEqual(values, sorted(values), (stage, values))
            self.assertTrue(all(isinstance(v, int) and 0 <= v <= 99 for v in values), values)
            self.assertGreaterEqual(max(values), 60, (stage, values))
            self.assertLess(values[0], 20, (stage, values))
        patch = [e.get("progress") for _, _, e in writes if e["stage"] == "patch"]
        self.assertIn({"done": 1, "item": "Tweak.dylib"}, patch)
        self.assertEqual(patch[-1], {"done": 2, "item": "Cephei.framework"})
        # Progress-only writes keep their distance.
        for (t, _, e), (pt, _, pe) in zip(writes[1:], writes):
            if e["stage"] == pe["stage"]:
                self.assertGreaterEqual(t - pt, 0.3 - 0.05)
        job.reload()
        self.assertEqual(job.status["stage"], "pack")

    def test_process_terminal_status_has_no_progress(self):
        self.run.PROGRESS_EVERY = 0.3
        self.run.SCAN_EVERY = 0.2
        self.run.CYAN = self.fake_cyan(PROGRESS_CYAN)
        job = self.job(options={"compress": 0})
        seen = []
        real_set = jq.Job.set_status

        def spy(j, state, **extra):
            seen.append((state, extra))
            return real_set(j, state, **extra)

        with mock.patch.object(jq.Job, "set_status", spy):
            self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.DONE, job.status)
        self.assertTrue(any("progress" in e for s, e in seen if s == jq.RUNNING))
        self.assertNotIn("progress", job.status)
        self.assertNotIn("stage", job.status)
        for state, extra in seen:
            if state != jq.RUNNING:
                self.assertNotIn("progress", extra)

    def test_sigkill_is_oom(self):
        script = self.fake_cyan("import os\nprint('[*] extracting ipa..', flush=True)\nos.kill(os.getpid(), 9)\n")
        outcome, tail = self.run.run_tool(self.job(), [script])
        self.assertEqual(outcome, "oom")
        self.assertEqual(tail, ["[*] extracting ipa.."])

    def test_status_write_error_does_not_fail(self):
        script = self.fake_cyan(FAKE_CYAN)
        job = self.job()

        def boom(j, state, **extra):
            raise OSError("gone")

        with mock.patch.object(jq.Job, "set_status", boom):
            outcome, _ = self.run.run_tool(job, [script, job.p("out", "patched.ipa")])
        self.assertEqual(outcome, "ok")


if __name__ == "__main__":
    unittest.main()
