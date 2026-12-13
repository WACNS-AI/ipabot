import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
import zipfile

from common import jobqueue as jq
from common import options as opt
from worker import safety
from bot import janitor

MB = 1024 * 1024


def make_zip(path, entries, symlinks=None):
    """entries: name -> bytes; symlinks: name -> target."""
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target)
    return path


def make_ipa(path, extra=None, symlinks=None):
    entries = {"Payload/Test.app/Info.plist": b"<plist/>", "Payload/Test.app/Test": b"\xcf\xfa\xed\xfe" + b"\0" * 60}
    entries.update(extra or {})
    return make_zip(path, entries, symlinks)


class OptionsTest(unittest.TestCase):
    def test_validate(self):
        self.assertEqual(opt.validate_value("name", " My App "), "My App")
        self.assertIsNone(opt.validate_value("name", "-o /etc/x"))
        self.assertIsNone(opt.validate_value("name", "bad\nname"))
        self.assertEqual(opt.validate_value("version", "1.2.3-beta"), "1.2.3-beta")
        self.assertIsNone(opt.validate_value("version", "-1"))
        self.assertEqual(opt.validate_value("bundle_id", "com.example.app"), "com.example.app")
        self.assertIsNone(opt.validate_value("bundle_id", "com..x"))
        self.assertIsNone(opt.validate_value("bundle_id", "com.x/../y"))
        self.assertEqual(opt.validate_value("min_os", "15.0"), "15.0")
        self.assertIsNone(opt.validate_value("min_os", "15.0; rm"))
        self.assertIsNone(opt.validate_value("unknown", "x"))

    def test_args(self):
        args = opt.option_args({"fakesign": True, "no_watch": True, "name": "X",
                                "bundle_id": "a.b", "evil": "-o", "thin": "yes"})
        self.assertIn("-s", args)
        self.assertIn("-w", args)
        self.assertNotIn("-q", args)  # "yes" is not True
        self.assertEqual(args[args.index("-n") + 1], "X")
        self.assertEqual(args[-2:], ["-c", "6"])
        self.assertNotIn("-o", args)


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def p(self, name):
        return os.path.join(self.d, name)

    def test_good_ipa(self):
        r = safety.check_ipa(make_ipa(self.p("a.ipa")), 10 * MB, 1000)
        self.assertEqual(r.entries, 2)

    def test_traversal(self):
        make_ipa(self.p("a.ipa"), {"Payload/../../evil": b"x"})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("a.ipa"), 10 * MB, 1000)

    def test_absolute(self):
        make_ipa(self.p("a.ipa"), {"/etc/evil": b"x"})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("a.ipa"), 10 * MB, 1000)

    def test_too_big(self):
        make_ipa(self.p("a.ipa"), {"Payload/Test.app/big": b"\0" * (2 * MB)})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("a.ipa"), 1 * MB, 1000)

    def test_too_many_entries(self):
        make_ipa(self.p("a.ipa"), {f"Payload/Test.app/f{i}": b"" for i in range(20)})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("a.ipa"), 10 * MB, 10)

    def test_symlinks(self):
        make_ipa(self.p("ok.ipa"), symlinks={"Payload/Test.app/Frameworks/link": "../Test"})
        safety.check_ipa(self.p("ok.ipa"), 10 * MB, 1000)
        make_ipa(self.p("bad.ipa"), symlinks={"Payload/Test.app/link": "/etc/passwd"})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("bad.ipa"), 10 * MB, 1000)
        make_ipa(self.p("bad2.ipa"), symlinks={"Payload/link": "../../../jobs"})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("bad2.ipa"), 10 * MB, 1000)

    def test_not_ipa(self):
        make_zip(self.p("x.ipa"), {"foo.txt": b"x"})
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("x.ipa"), 10 * MB, 1000)
        with open(self.p("y.ipa"), "wb") as f:
            f.write(b"not a zip")
        with self.assertRaises(safety.UnsafeInput):
            safety.check_ipa(self.p("y.ipa"), 10 * MB, 1000)

    def test_bundle_zip(self):
        make_zip(self.p("fw.zip"), {"Foo.framework/Foo": b"x", "Foo.framework/Info.plist": b"x",
                                    "__MACOSX/._Foo": b"x"})
        items = safety.extract_bundle_zip(self.p("fw.zip"), self.p("out"), 10 * MB, 100)
        self.assertEqual([os.path.basename(i) for i in items], ["Foo.framework"])
        make_zip(self.p("sl.zip"), {"Foo.framework/Foo": b"x"}, symlinks={"Foo.framework/l": "Foo"})
        with self.assertRaises(safety.UnsafeInput):
            safety.extract_bundle_zip(self.p("sl.zip"), self.p("out2"), 10 * MB, 100)
        make_zip(self.p("none.zip"), {"readme.txt": b"x"})
        with self.assertRaises(safety.UnsafeInput):
            safety.extract_bundle_zip(self.p("none.zip"), self.p("out3"), 10 * MB, 100)

    def cyan(self, name, config, extra=None):
        entries = {"config.json": json.dumps(config).encode()}
        entries.update(extra or {})
        return make_zip(self.p(name), entries)

    def test_cyan_file(self):
        ok = self.cyan("ok.cyan", {"n": "Name", "fakesign": True, "f": True},
                       {"inject/a.dylib": b"x"})
        safety.check_cyan_file(ok, 10 * MB, 100)
        for bad in ({"o": "/jobs/other/out.ipa"}, {"output": "x"}, {"i": "x"},
                    {"n": "-x"}, {"fakesign": "yes"}, {"f": "/etc"}, {"overwrite": True}):
            with self.assertRaises(safety.UnsafeInput, msg=str(bad)):
                safety.check_cyan_file(self.cyan("bad.cyan", bad), 10 * MB, 100)
        with self.assertRaises(safety.UnsafeInput):
            safety.check_cyan_file(self.cyan("e.cyan", {}, {"other.txt": b"x"}), 10 * MB, 100)

    def test_deb_and_macho(self):
        with open(self.p("a.deb"), "wb") as f:
            f.write(b"!<arch>\nrest")
        safety.check_deb(self.p("a.deb"))
        with open(self.p("b.deb"), "wb") as f:
            f.write(b"PK\x03\x04")
        with self.assertRaises(safety.UnsafeInput):
            safety.check_deb(self.p("b.deb"))
        with open(self.p("a.dylib"), "wb") as f:
            f.write(b"\xcf\xfa\xed\xfe....")
        safety.check_macho(self.p("a.dylib"))
        with self.assertRaises(safety.UnsafeInput):
            safety.check_macho(self.p("a.deb"))


class QueueTest(unittest.TestCase):
    def test_flow(self):
        root = tempfile.mkdtemp()
        a = jq.create(root, 1, 1)
        time.sleep(0.01)
        b = jq.create(root, 2, 2)
        b.spec["created"] += 1
        b.save_spec()
        self.assertIsNone(jq.next_queued(root))
        a.set_status(jq.QUEUED)
        b.set_status(jq.QUEUED)
        self.assertEqual(jq.queue_position(root, b.id), 2)
        self.assertEqual(jq.next_queued(root).id, a.id)
        a.request_cancel()
        self.assertEqual(jq.next_queued(root).id, b.id)
        self.assertEqual(len(jq.active_jobs(root)), 2)
        self.assertIsNone(jq.load(root, "../etc"))
        self.assertTrue(jq.is_job_id(a.id))


class WorkerTest(unittest.TestCase):
    def setUp(self):
        from worker import run
        self.run = run
        self.root = tempfile.mkdtemp()
        run.JOBS_DIR = self.root

    def job(self, **spec):
        job = jq.create(self.root, 1, 1)
        make_ipa(job.p("in", "app.ipa"))
        job.spec.update(ipa="app.ipa", **spec)
        job.save_spec()
        return job

    def test_command(self):
        job = self.job(options={"fakesign": True, "name": "N"})
        with open(job.p("in", "t.dylib"), "wb") as f:
            f.write(b"\xcf\xfa\xed\xfe")
        job.spec["files"] = ["t.dylib"]
        cmd = self.run.build_command(job)
        self.assertEqual(cmd[:3], [self.run.CYAN, "-i", job.p("in", "app.ipa")])
        self.assertIn("--overwrite", cmd)
        self.assertIn(job.p("in", "t.dylib"), cmd)
        self.assertIn("-s", cmd)

    def test_bad_names(self):
        for name in ("../x", "/etc/passwd", ".hidden", None):
            job = self.job()
            job.spec["ipa"] = name
            with self.assertRaises(self.run.JobError):
                self.run.build_command(job)

    @unittest.skipUnless(os.name == "posix", "needs process groups")
    def test_run_tool(self):
        job = self.job()
        self.run.TIMEOUT = 2
        outcome, tail = self.run.run_tool(job, [sys.executable, "-c", "print('[*] hi')"])
        self.assertEqual((outcome, tail), ("ok", ["[*] hi"]))
        outcome, _ = self.run.run_tool(job, [sys.executable, "-c", "import time; time.sleep(30)"])
        self.assertEqual(outcome, "timeout")
        outcome, tail = self.run.run_tool(job, [sys.executable, "-c", "import sys; sys.exit('[!] bad')"])
        self.assertEqual((outcome, tail), ("failed", ["[!] bad"]))

    @unittest.skipUnless(os.name == "posix", "needs process groups")
    def test_process_failure_cleans_inputs(self):
        job = self.job()
        self.run.CYAN = sys.executable  # "python -i app.ipa ..." will fail
        self.run.TIMEOUT = 10
        self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.FAILED)
        self.assertFalse(os.path.exists(job.p("in")))

    def test_rejected_input(self):
        job = self.job()
        make_zip(job.p("in", "app.ipa"), {"x": b"y"})
        self.run.process(job)
        job.reload()
        self.assertEqual(job.state, jq.FAILED)
        self.assertEqual(job.status["error"], "rejected before patching")


class JanitorTest(unittest.TestCase):
    def test_cache(self):
        root = tempfile.mkdtemp()
        tok = os.path.join(root, "123_ABC")
        os.makedirs(os.path.join(tok, "documents"))
        old = os.path.join(tok, "documents", "file_0.ipa")
        binlog = os.path.join(tok, "td.binlog")
        for p in (old, binlog):
            with open(p, "w") as f:
                f.write("x")
            os.utime(p, (time.time() - 7200, time.time() - 7200))
        self.assertEqual(janitor.sweep_bot_api_cache(root, 3600), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(binlog))

    def test_jobs(self):
        root = tempfile.mkdtemp()
        old = jq.create(root, 1, 1)
        old.spec["created"] -= 7200
        old.save_spec()
        running = jq.create(root, 1, 1)
        running.spec["created"] -= 7200
        running.save_spec()
        running.set_status(jq.RUNNING, started=time.time())
        fresh = jq.create(root, 1, 1)
        os.makedirs(os.path.join(root, "stray"))
        os.utime(os.path.join(root, "stray"), (time.time() - 7200, time.time() - 7200))
        removed = janitor.sweep_jobs(root, 3600, 600)
        self.assertEqual(removed, 2)
        self.assertEqual({j.id for j in jq.all_jobs(root)}, {running.id, fresh.id})

    def _finished_job(self, root, created_ago, finished_ago, state=jq.DONE):
        now = time.time()
        job = jq.create(root, 1, 1)
        job.spec["created"] = now - created_ago
        job.save_spec()
        job.set_status(state, started=now - created_ago, finished=now - finished_ago)
        return job

    def test_jobs_finished_just_now_survive(self):
        root = tempfile.mkdtemp()
        long_job = self._finished_job(root, 61 * 60, 5)
        failed = self._finished_job(root, 61 * 60, 5, jq.FAILED)
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 0)
        self.assertEqual({j.id for j in jq.all_jobs(root)}, {long_job.id, failed.id})

    def test_jobs_finished_long_ago_removed(self):
        root = tempfile.mkdtemp()
        self._finished_job(root, 2 * 3600, 61 * 60)
        self._finished_job(root, 2 * 3600, 61 * 60, jq.CANCELLED)
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 2)
        self.assertEqual(jq.all_jobs(root), [])

    def test_jobs_finished_without_finished_uses_updated(self):
        root = tempfile.mkdtemp()
        job = jq.create(root, 1, 1)
        job.spec["created"] -= 7200
        job.save_spec()
        job.set_status(jq.DONE)  # 'updated' is now
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 0)

    def test_jobs_keep_tracked(self):
        root = tempfile.mkdtemp()
        tracked = self._finished_job(root, 3 * 3600, 2 * 3600)
        other = self._finished_job(root, 3 * 3600, 2 * 3600)
        removed = janitor.sweep_jobs(root, 3600, 600, keep=frozenset({tracked.id}))
        self.assertEqual(removed, 1)
        self.assertEqual({j.id for j in jq.all_jobs(root)}, {tracked.id})
        self.assertFalse(os.path.exists(other.path))

    def test_jobs_leave_recipes_alone(self):
        root = tempfile.mkdtemp()
        rdir = os.path.join(root, janitor.RECIPES)
        os.makedirs(rdir)
        week_old = os.path.join(rdir, "1.json")
        with open(week_old, "w") as f:
            f.write("{}")
        long_ago = time.time() - 8 * 86400
        for p in (week_old, rdir):
            os.utime(p, (long_ago, long_ago))
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 0)
        self.assertTrue(os.path.isfile(week_old))

    def test_library_is_never_swept(self):
        root = tempfile.mkdtemp()
        ldir = os.path.join(root, janitor.LIBRARY)
        os.makedirs(ldir)
        saved = os.path.join(ldir, "1.json")
        with open(saved, "w") as f:
            f.write("{}")
        long_ago = time.time() - 90 * 86400
        for p in (saved, ldir):
            os.utime(p, (long_ago, long_ago))
        self.assertEqual(janitor.LIBRARY, ".library")
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 0)
        self.assertEqual(janitor.sweep_recipes(root), 0)
        self.assertTrue(os.path.isfile(saved))

    def test_presets_are_never_swept(self):
        root = tempfile.mkdtemp()
        pdir = os.path.join(root, janitor.PRESETS)
        os.makedirs(pdir)
        saved = os.path.join(pdir, "1.json")
        with open(saved, "w") as f:
            f.write("{}")
        long_ago = time.time() - 90 * 86400
        for p in (saved, pdir):
            os.utime(p, (long_ago, long_ago))
        self.assertEqual(janitor.PRESETS, ".presets")
        self.assertEqual(janitor.sweep_jobs(root, 3600, 600), 0)
        self.assertEqual(janitor.sweep_recipes(root), 0)
        self.assertTrue(os.path.isfile(saved))

    def test_recipes_expire_after_a_week(self):
        root = tempfile.mkdtemp()
        rdir = os.path.join(root, janitor.RECIPES)
        os.makedirs(rdir)
        now = time.time()
        ages = {"1.json": 8 * 86400, "2.json": 6 * 86400, "3.json.ab12.tmp": 8 * 86400}
        for name, age in ages.items():
            p = os.path.join(rdir, name)
            with open(p, "w") as f:
                f.write("{}")
            os.utime(p, (now - age, now - age))
        self.assertEqual(janitor.sweep_recipes(root, now=now), 2)
        self.assertEqual(os.listdir(rdir), ["2.json"])
        self.assertEqual(janitor.RECIPE_TTL, 7 * 86400)

    def test_recipes_missing_folder(self):
        self.assertEqual(janitor.sweep_recipes(tempfile.mkdtemp()), 0)


if __name__ == "__main__":
    unittest.main()
