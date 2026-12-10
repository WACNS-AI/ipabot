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
            "d": "enable_documents", "i": "ignore_encrypted"})
        self.assertEqual(opt.VALUE_CODES, {"n": "name", "v": "version", "b": "bundle_id",
                                           "m": "min_os"})
        for key in opt.SHORT.values():
            self.assertTrue(key in opt.TOGGLES or key in opt.ADVANCED_TOGGLES)
        self.assertEqual(set(opt.VALUE_CODES.values()), set(opt.VALUES))
        self.assertEqual(opt.COMPRESS_CHOICES, (0, 1, 6, 9))
        self.assertEqual(opt.COMPRESS_DEFAULT, 6)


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
        self._saved = (run.JOBS_DIR, run.CYAN)
        run.JOBS_DIR = self.root

    def tearDown(self):
        self.run.JOBS_DIR, self.run.CYAN = self._saved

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


class WorkerStatusTest(_WorkerBase):
    def run_with(self, outcome, tail, write_out=False):
        job = self.job()

        def fake(j, cmd):
            if write_out:
                with open(j.p("out", "patched.ipa"), "wb") as f:
                    f.write(b"ipa!")
            return outcome, list(tail)

        t0 = time.time()
        with mock.patch.object(self.run, "run_tool", fake):
            self.run.process(job)
        job.reload()
        self.assertIsInstance(job.status["started"], float)
        self.assertGreaterEqual(job.status["started"], t0 - 1)
        self.assertGreaterEqual(job.status["finished"], job.status["started"])
        return job

    def test_done(self):
        job = self.run_with("ok", ["[*] done"], write_out=True)
        self.assertEqual(job.state, jq.DONE)
        self.assertEqual(job.status["reason"], "ok")
        self.assertEqual(job.status["size"], 4)
        self.assertEqual(job.status["result"], "out/patched.ipa")
        self.assertEqual(job.status["log"], ["[*] done"])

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


if __name__ == "__main__":
    unittest.main()
