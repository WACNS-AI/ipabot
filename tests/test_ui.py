"""Tests for bot/ui.py: limits, callback grammar and escaping. Needs aiogram (skipped without it)."""

from __future__ import annotations

import html.parser
import importlib.util
import random
import re
import unittest

HAVE_AIOGRAM = importlib.util.find_spec("aiogram") is not None

if HAVE_AIOGRAM:
    from bot import ui  # imported unguarded: a broken ui must fail, not skip
    from common import options as opt

TAG = "a1b2c3"
JOB_ID = "1700000000-000000" + TAG
ALLOWED_TAGS = {"b", "i", "code", "blockquote", "pre", "u", "s"}
BIDI = "‮⁦‏؜"
EVIL = '<b>&"</b>' + BIDI


def all_on_options(name="Hello"):
    o = {k: True for k in opt.TOGGLES}
    o.pop("remove_encrypted")
    o.update(name=name, version="1.2.3-beta", bundle_id="com.example." + "a" * 140, min_os="15.4.1",
             compress=9, ignore_encrypted=True)
    return o


def max_ctx(hostile: str = "", long_amp: bool = False) -> "ui.Ctx":
    """20 add-ons with 100-character names, every option on, a 20x300 log."""
    files, cyan = [], []
    for i in range(20):
        base = (hostile or "x") * 100
        name = (base[:90] + f"{i:02d}" + ("&" * 8 if long_amp else "x" * 8))[:96]
        (cyan if i % 5 == 0 else files).append(name + (".cyan" if i % 5 == 0 else ".dylib"))
    fill = (hostile or "<") * 300
    spec = {
        "ipa": "app.ipa", "ipa_name": (hostile or "A") * 100 + ".ipa", "ipa_size": 1536 * 1024 * 1024,
        "info": {"name": (hostile or "N") * 64, "bundle_id": (hostile or "b") * 64,
                 "version": (hostile or "1") * 64, "build": (hostile or "9") * 64,
                 "min_os": (hostile or "1") * 64, "n_ext": 12, "has_watch": True},
        "files": files, "cyan": cyan, "icon": "icon.png", "plist": "merge.plist",
        "entitlements": "app.entitlements", "options": all_on_options(),
    }
    status = {"state": "failed", "started": 1000.0, "finished": 1600.0, "size": 900 * 1024 * 1024,
              "error": (hostile or "E") * 400, "reason": "encrypted",
              "log": [(fill[:300]) for _ in range(20)]}
    sizes = {n: 123456789 for n in files + cyan}
    limits = {"max_upload_mb": 1536, "max_unpacked_mb": 4096, "timeout_min": 10, "max_files": 20,
              "max_queue": 3, "ttl_min": 60}
    return ui.Ctx(job_id=JOB_ID, spec=spec, status=status, file_sizes=sizes, limits=limits,
                  queue_pos=2, queue_total=3, now=1300.0, pending=False, plist_keys=512, ent_keys=40)


VIEW_NAMES = ("home", "opts", "adv", "details", "files", "discard", "receiving", "queued", "running",
              "cancelling", "kill", "uploading", "done", "failed", "cancelled")
PROMPT_KEYS = ("n", "v", "b", "m", "k", "l", "x", "name", "min_os", "entitlements")


def every_view(ctx):
    """(label, text, keyboard) for every view, with and without notices and errors."""
    out = []
    for name in VIEW_NAMES:
        t, kb = ui.render(ui.View(name), ctx)
        out.append((name, t, kb))
        t, kb = ui.render(ui.View(name, notice=ui.notice("invalid", input=EVIL * 30, reason=EVIL * 50)), ctx)
        out.append((name + "+notice", t, kb))
    for key in PROMPT_KEYS:
        for err in (None, ui.notice("invalid", input=EVIL * 30, reason=EVIL * 30), EVIL * 100):
            t, kb = ui.render(ui.View("prompt", prompt_key=key, error=err, notice=EVIL * 50), ctx)
            out.append((f"prompt:{key}", t, kb))
    return out


def callbacks(kb):
    if kb is None:
        return []
    return [b.callback_data for row in kb.inline_keyboard for b in row]


class TagChecker(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            self.errors.append(f"tag <{tag}>")
        for k, _v in attrs:
            if not (tag == "blockquote" and k == "expandable"):
                self.errors.append(f"attr {k} on {tag}")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unbalanced </{tag}>")
        else:
            self.stack.pop()

    def handle_entityref(self, name):
        if name not in ("amp", "lt", "gt"):
            self.errors.append(f"entity &{name};")

    def handle_charref(self, name):
        self.errors.append(f"charref &#{name};")


def check_html(tc: unittest.TestCase, text: str, label: str = "") -> None:
    p = TagChecker()
    p.feed(text)
    p.close()
    tc.assertEqual(p.errors, [], label)
    tc.assertEqual(p.stack, [], f"unclosed tags in {label}")
    stripped = re.sub(r"</?(b|i|code|blockquote|pre|u|s)( expandable)?>", "", text)
    tc.assertNotIn("<", stripped, label)
    tc.assertNotIn(">", stripped, label)
    tc.assertIsNone(re.search(r"&(?!(amp|lt|gt);)", stripped), label)
    for ch in BIDI + "\x00\x1b":
        tc.assertNotIn(ch, text, label)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Limits(unittest.TestCase):
    def contexts(self):
        yield "plain", max_ctx()
        yield "hostile", max_ctx(EVIL)
        yield "amp", max_ctx("&", long_amp=True)
        yield "lt", max_ctx("<")
        c = max_ctx(EVIL)
        c.spec["info"] = None
        yield "noinfo", c
        c = max_ctx("&")
        c.status["reason"] = "rejected"
        c.status["log"] = ["&" * 300] * 20
        yield "rejected", c
        c = max_ctx("\U0001F600")  # astral: 2 UTF-16 units each
        yield "astral", c

    def test_every_view_fits(self):
        for label, ctx in self.contexts():
            for name, text, kb in every_view(ctx):
                with self.subTest(ctx=label, view=name):
                    self.assertLessEqual(len(text), ui.MAX_TEXT)
                    self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                    self.assertTrue(text.strip())
                    check_html(self, text, f"{label}/{name}")
            cap = ui.caption(ctx)
            with self.subTest(ctx=label, view="caption"):
                self.assertLessEqual(ui.ulen(cap), ui.MAX_CAPTION)
                check_html(self, cap, f"{label}/caption")

    def test_caption_keeps_blockquote_when_it_fits(self):
        ctx = max_ctx()
        cap = ui.caption(ctx)
        self.assertIn("<blockquote expandable>", cap)
        self.assertLessEqual(len(cap), ui.MAX_CAPTION)
        ctx.spec["files"], ctx.spec["cyan"] = ["a.dylib"], []
        cap = ui.caption(ctx)
        self.assertIn("a.dylib", cap)
        self.assertIn("Compression 9", cap)

    def test_failed_log_is_fitted_and_escaped(self):
        ctx = max_ctx()
        ctx.status["log"] = ["[!] <boom> encrypted"] + ["<" * 300] * 20
        text, kb = ui.render(ui.View("failed"), ctx)
        self.assertIsNone(kb)
        self.assertLessEqual(len(text), ui.MAX_TEXT)
        self.assertIn("&lt;", text)
        self.assertIn("more</i>", text)
        self.assertIn("Ignore encryption check", text)  # the encrypted hint
        ctx.status["log"] = ["[!] <boom> encrypted"]
        text, _ = ui.render(ui.View("failed"), ctx)
        self.assertIn("&lt;boom&gt;", text)

    def test_no_keyboard_views(self):
        ctx = max_ctx()
        for name in ("receiving", "uploading", "done", "failed", "cancelled", "cancelling"):
            self.assertIsNone(ui.render(ui.View(name), ctx)[1], name)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Callbacks(unittest.TestCase):
    def variants(self):
        for pending in (False, True):
            for e_on in (False, True):
                for hostile in ("", EVIL):
                    c = max_ctx(hostile)
                    c.pending = pending
                    o = dict(c.spec["options"])
                    if not e_on:
                        o.pop("remove_extensions")
                        o["remove_encrypted"] = True
                    c.spec["options"] = o
                    yield c
                    c2 = max_ctx(hostile)
                    c2.pending = pending
                    c2.spec["options"] = {}
                    c2.spec.update(icon=None, plist=None, entitlements=None)
                    yield c2

    def test_every_callback_is_valid(self):
        seen = set()
        for ctx in self.variants():
            n_items = len(ctx.spec["files"]) + len(ctx.spec["cyan"])
            for name, _text, kb in every_view(ctx):
                for data in callbacks(kb):
                    with self.subTest(view=name, data=data):
                        self.assertIsInstance(data, str)
                        self.assertLessEqual(len(data.encode("utf-8")), 64)
                        parsed = ui.parse_cb(data)
                        self.assertIsNotNone(parsed)
                        tag, verb, args = parsed
                        self.assertEqual(tag, TAG)
                        self.assertIn(verb, ui.VERBS)
                        self.assertTrue(ui.valid_args(verb, args, n_items))
                        seen.add(verb)
        self.assertTrue({"p", "t", "v", "u", "clr", "rm", "c", "go", "x", "x!", "k", "k!"} <= seen, seen)

    def test_rm_binds_name(self):
        ctx = max_ctx()
        _, kb = ui.render(ui.View("files"), ctx)
        names = ctx.spec["files"] + ctx.spec["cyan"]
        rms = [d for d in callbacks(kb) if ":rm:" in d]
        self.assertEqual(len(rms), len(names))
        for d in rms:
            _, _, (i, h) = ui.parse_cb(d)
            self.assertEqual(ui.h4(names[int(i)]), h)
        self.assertFalse(ui.valid_args("rm", ["20", "abcd"], 20))
        self.assertTrue(ui.valid_args("rm", ["19", "abcd"], 20))

    def test_e_hides_g(self):
        ctx = max_ctx()
        ctx.spec["options"] = {"remove_extensions": True}
        data = callbacks(ui.render(ui.View("opts"), ctx)[1])
        self.assertIn(f"{TAG}:t:e:0", data)
        self.assertFalse(any(":t:g:" in d for d in data))
        ctx.spec["options"] = {}
        data = callbacks(ui.render(ui.View("opts"), ctx)[1])
        self.assertIn(f"{TAG}:t:e:1", data)
        self.assertIn(f"{TAG}:t:g:1", data)

    def test_start_hidden_while_pending_or_no_ipa(self):
        ctx = max_ctx()
        self.assertIn(f"{TAG}:go", callbacks(ui.render(ui.View("home"), ctx)[1]))
        ctx.pending = True
        self.assertNotIn(f"{TAG}:go", callbacks(ui.render(ui.View("home"), ctx)[1]))
        ctx.pending = False
        ctx.spec["ipa"] = None
        self.assertNotIn(f"{TAG}:go", callbacks(ui.render(ui.View("home"), ctx)[1]))

    def test_compress_current_marked(self):
        ctx = max_ctx()
        ctx.spec["options"] = {}
        kb = ui.render(ui.View("adv"), ctx)[1]
        texts = [b.text for row in kb.inline_keyboard for b in row]
        self.assertIn("• 6 Normal •", texts)

    def test_parse_cb_rejects(self):
        bad = ["go", "menu", "cancel", "icon", "t:x", "v:x", "t:fakesign", "zzzzzz:go", "a1b2c3:t:z:1",
               "a1b2c3:rm:-1:0", "a1b2c3:rm:1", "a1b2c3:rm:01:abcd", "a1b2c3:rm:1:zzzz",
               "A1B2C3:go", "a1b2c3:go\n", "a1b2c3:go:1", "a1b2c3:zz", "a1b2c3:p", "a1b2c3:p:z",
               "a1b2c3:c:5", "a1b2c3:c:06", "a1b2c3:t:s:2", "a1b2c3:v:z", "a1b2c3:u:n", "a1b2c3:clr:q",
               "a1b2c3:k!:1", "a1b2c3:x!!", "", "a1b2c3:", "a" * 65, "a1b2c3:go" + " " * 56,
               None, 5, b"a1b2c3:go"]
        for d in bad:
            with self.subTest(data=d):
                self.assertIsNone(ui.parse_cb(d))
        rnd = random.Random(1234)
        for _ in range(500):
            raw = bytes(rnd.randrange(256) for _ in range(rnd.randrange(1, 70)))
            d = raw.decode("latin-1")
            r = ui.parse_cb(d)
            self.assertIsNone(r, d)

    def test_parse_cb_accepts(self):
        self.assertEqual(ui.parse_cb("a1b2c3:rm:19:ffff"), ("a1b2c3", "rm", ["19", "ffff"]))
        self.assertEqual(ui.parse_cb("a1b2c3:x!"), ("a1b2c3", "x!", []))
        self.assertEqual(ui.parse_cb("a1b2c3:t:i:1"), ("a1b2c3", "t", ["i", "1"]))
        self.assertEqual(ui.parse_cb("a1b2c3:c:0"), ("a1b2c3", "c", ["0"]))
        self.assertEqual(ui.parse_cb("a1b2c3:clr:k"), ("a1b2c3", "clr", ["k"]))
        self.assertEqual(ui.tag_of(JOB_ID), TAG)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Escaping(unittest.TestCase):
    def test_e(self):
        self.assertEqual(ui.e('<b>&"</b>' + BIDI + "\x00"), '&lt;b&gt;&amp;"&lt;/b&gt;')
        self.assertEqual(ui.e(None), "")
        self.assertEqual(ui.e(5), "5")

    def test_clip(self):
        for raw in ("&" * 50, "<>" * 40, "a&b<c>" * 20, EVIL * 20, "\U0001F600" * 40, "plain " * 30):
            for n in range(0, 80):
                c = ui.clip(raw, n)
                with self.subTest(raw=raw[:10], n=n):
                    self.assertLessEqual(len(ui.e(c)), n)
                    self.assertLessEqual(ui.ulen(ui.e(c)), n)
                    esc = ui.e(c)
                    self.assertIsNone(re.search(r"&(?!(amp|lt|gt);)", esc))
                    self.assertFalse(re.search(r"&[a-z]*$", esc))
        self.assertEqual(ui.clip("short", 10), "short")
        self.assertTrue(ui.clip("x" * 20, 10).endswith("…"))

    def test_fit_lines(self):
        lines = [f"line {i} " + "y" * 50 for i in range(100)]
        out = ui.fit_lines(lines, 500)
        self.assertLessEqual(ui.ulen("\n".join(out)), 500)
        self.assertTrue(out[-1].startswith("<i>…and "))
        out = ui.fit_lines(lines, 500, keep="end")
        self.assertTrue(out[0].startswith("<i>…and "))
        self.assertEqual(out[-1], lines[-1])
        self.assertEqual(ui.fit_lines(lines[:2], 500), lines[:2])
        self.assertEqual(len(ui.fit_lines(lines[:20], 5000, max_lines=8)), 9)

    def test_fuzz_every_string_field(self):
        ctx = max_ctx(EVIL)
        ctx.spec["options"] = all_on_options(name='<b>&"</b>x')
        ctx.status["error"] = EVIL
        ctx.status["log"] = [EVIL] * 20
        ctx.spec.update(icon=EVIL, plist=EVIL, entitlements=EVIL)
        texts = [t for _, t, _ in every_view(ctx)]
        texts += [ui.caption(ctx), ui.welcome(ctx.limits), ui.status_idle(EVIL, EVIL, EVIL),
                  ui.refused_reply(EVIL), ui.SEND_IPA_FIRST, ui.ALREADY_BUSY, ui.UPLOAD_FAILED,
                  ui.DONE_ABOVE,
                  ui.NOTHING_TO_CANCEL]
        for k in ("added", "replaced"):
            texts.append(ui.notice(k, name=EVIL, kind=EVIL, size=EVIL))
            texts.append(ui.notice(k, what="l", keys=3))
        texts += [ui.notice("refused_type", name=EVIL), ui.notice("too_big", name=EVIL, size=10, limit=EVIL),
                  ui.notice("dup", name=EVIL), ui.notice("limit", max_files=EVIL),
                  ui.notice("recv_failed", name=EVIL), ui.notice("queue_full"),
                  ui.notice("invalid", input=EVIL, reason=EVIL), ui.notice("low_disk", free_gb=EVIL),
                  ui.notice("icon_hint")]
        for reason in ("ok", "timeout", "too_big", "rejected", "encrypted", "failed", "cancelled",
                       "restarted", "oom", "???", None):
            texts.append(ui.hint(reason))
        for t in texts:
            check_html(self, t, t[:60])
            self.assertNotIn("<b>&", t.replace("<b>&lt;", ""))  # hostile markup never survives raw

    def test_plain_texts(self):
        for t in (ui.STALE_ALERT, ui.ALREADY_QUEUED_TOAST, ui.ALREADY_RUNNING_TOAST, ui.queue_full_alert(3, 3)):
            self.assertLessEqual(len(t), 200)
            self.assertNotIn("<", t)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Content(unittest.TestCase):
    def test_hint_reason_codes(self):
        self.assertIn("encrypted", ui.hint("encrypted"))
        self.assertIn("Thin to arm64", ui.hint("timeout"))
        self.assertIn("too big", ui.hint("too_big"))
        self.assertIn("Send the .ipa again", ui.hint("restarted"))
        self.assertIn("Thin to arm64", ui.hint("oom"))
        self.assertEqual(ui.hint("failed"), ui.hint("whatever"))

    def test_out_name(self):
        self.assertEqual(ui.out_name({"ipa_name": "My_App.ipa"}), "My_App-patched.ipa")
        self.assertEqual(ui.out_name({"ipa_name": "My_App.ipa", "options": {"name": "Hello"}}),
                         "Hello-patched.ipa")
        self.assertEqual(ui.out_name({"ipa_name": "x.ipa", "info": {"name": "Info"}}), "x-patched.ipa")
        self.assertEqual(ui.out_name({"options": {"name": "Wéird / App"}}), "Wéird___App-patched.ipa")
        self.assertEqual(ui.out_name({"ipa_name": "Hello.ipa"}), "Hello-patched.ipa")
        n = ui.out_name({"ipa_name": "x" * 300 + ".ipa"})
        self.assertLessEqual(len(n), 100)
        self.assertRegex(n, r"^[A-Za-z0-9._+\-]+$")
        self.assertEqual(ui.out_name({"options": {"name": "..."}}), "app-patched.ipa")
        self.assertEqual(ui.out_name({}), "app-patched.ipa")
        self.assertEqual(ui.out_name({"options": {"name": "..."}, "info": {"bundle_id": "com.example.Foo"}}),
                         "Foo-patched.ipa")

    def test_out_name_unicode(self):
        arabic = "تطبيق رائع"
        n = ui.out_name({"ipa_name": arabic + ".ipa"})
        self.assertEqual(n, "تطبيق_رائع-patched.ipa")
        n = ui.out_name({"ipa_name": "مرحباً" + BIDI + "/..\\\x00\x1b" * 40 + "عالم" * 60 + ".ipa"})
        self.assertIn("مرحب", n)
        self.assertLessEqual(len(n), 100)
        for ch in "/\\\x00\x1b" + BIDI:
            self.assertNotIn(ch, n)
        self.assertTrue(n.endswith("-patched.ipa"))
        for raw in (EVIL, "\u202e" * 5, "a\u0000b", "Ünïcødé 日本語 😀"):
            n = ui.out_name({"options": {"name": raw}}) if "\u0000" not in raw else ui.out_name({"ipa_name": raw})
            self.assertTrue(all(ch.isalnum() or ch in "._+-" or ui.unicodedata.category(ch) in ("Mn", "Mc")
                                for ch in n), n)

    def test_display_file_name(self):
        self.assertEqual(ui.display_file_name("تطبيق.ipa"), "تطبيق.ipa")
        self.assertEqual(ui.display_file_name("C:\\x\\y/My App.ipa"), "My App.ipa")
        self.assertEqual(ui.display_file_name("a" + BIDI + "\x00b.ipa"), "ab.ipa")
        long = ui.display_file_name("ن" * 300 + ".ipa")
        self.assertEqual(len(long), 100)
        self.assertTrue(long.endswith(".ipa"))
        self.assertEqual(ui.display_file_name(None), "")

    def test_mid_keeps_extension(self):
        self.assertEqual(ui._mid("short.deb", 28), "short.deb")
        for name in ("YTLite_5.0.1_iphoneos-arm.deb", "x" * 300 + ".dylib", "a." + "z" * 200, EVIL * 20 + ".cyan"):
            for n in (28, 60):
                m = ui._mid(name, n)
                with self.subTest(name=name[:20], n=n):
                    self.assertLessEqual(len(m), n)
                    if len(name) > n:
                        self.assertIn("…", m)
                    ext = name.rsplit(".", 1)[-1]
                    if len(ext) < n // 2:
                        self.assertTrue(m.endswith("." + ext), m)
        self.assertEqual(ui._mid("YTLite_5.0.1_iphoneos-arm.deb", 29), "YTLite_5.0.1_iphoneos-arm.deb")
        self.assertEqual(ui._mid("YTLite_5.0.1_iphoneos-arm.deb", 25), "YTLite_5.0.1_ipho…arm.deb")

    def test_plurals(self):
        self.assertEqual(ui._n(0, "extension"), "No extensions")
        self.assertEqual(ui._n(1, "extension"), "1 extension")
        self.assertEqual(ui._n(9, "extension"), "9 extensions")
        self.assertEqual(ui._n(2, "child", "children"), "2 children")
        ctx = max_ctx()
        for count in (0, 1, 2):
            ctx.spec["files"] = [f"f{i}.dylib" for i in range(count)]
            ctx.spec["cyan"] = []
            ctx.spec["info"]["n_ext"] = count
            ctx.spec["options"] = {"thin": True} if count == 1 else {}
            for label, text, _kb in every_view(ctx):
                with self.subTest(count=count, view=label):
                    self.assertNotIn("(s)", text)
                    self.assertNotIn("……", text)

    def test_no_double_ellipsis_or_plural_s(self):
        for ctx in (max_ctx(), max_ctx(EVIL), max_ctx("…"), ui.Ctx(job_id=JOB_ID)):
            for label, text, _kb in every_view(ctx):
                with self.subTest(view=label):
                    self.assertNotIn("(s)", text)
                    if "…" not in str(ctx.spec.get("ipa_name")):
                        self.assertNotIn("……", text)

    def test_running_stages(self):
        ctx = max_ctx()
        ctx.status = {"state": "running", "started": 1000.0}
        labels = ("Checking files", "Unpacking", "Injecting 20 add-ons", "Packing (compression 9)")
        for i, stage in enumerate(ui.STAGES):
            ctx.status["stage"] = stage
            text, kb = ui.render(ui.View("running"), ctx)
            with self.subTest(stage=stage):
                check_html(self, text, stage)
                self.assertIn("<b>Patching</b>", text)
                self.assertIn("⏱ 5m 00s · max 10 min", text)
                self.assertIn("You can leave", text)
                for j, label in enumerate(labels):
                    mark = "✅" if j < i else "▶️" if j == i else "▫️"
                    self.assertIn(f"{mark} {label}", text)
                self.assertIn(f"{TAG}:k", callbacks(kb))
        for bad in (None, "", "evil<b>", EVIL, 5, ["pack"], "PACK", "done"):
            ctx.status["stage"] = bad
            text, _ = ui.render(ui.View("running"), ctx)
            with self.subTest(stage=bad):
                check_html(self, text, repr(bad))
                for mark in ("✅", "▶️", "▫️", "Unpacking"):
                    self.assertNotIn(mark, text)
        ctx.status.pop("stage")
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertNotIn("▶️", text)
        ctx.spec["files"], ctx.spec["cyan"], ctx.spec["options"] = [], [], {}
        ctx.status["stage"] = "patch"
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("▶️ Applying changes", text)
        self.assertIn("▫️ Packing (compression 6)", text)

    def test_failed_reasons(self):
        phrases = {"timeout": "took longer than 10 min", "too_big": "went over the disk limit",
                   "encrypted": "still encrypted", "restarted": "server restarted",
                   "oom": "ran out of memory", "failed": "this app couldn't be patched"}
        for hostile in ("", EVIL):
            for reason in list(phrases) + ["weird", None, 5]:
                ctx = max_ctx(hostile)
                ctx.status["reason"] = reason
                ctx.status["error"] = "UNIQUE-ERROR" + hostile
                text, kb = ui.render(ui.View("failed"), ctx)
                with self.subTest(reason=reason, hostile=bool(hostile)):
                    self.assertIsNone(kb)
                    check_html(self, text, str(reason))
                    self.assertIn("❌ <b>Patching failed</b> — ", text)
                    self.assertLessEqual(text.count("UNIQUE-ERROR"), 1)
                    self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                    self.assertNotIn("cyan", text.split("<blockquote")[0])
                    if reason in phrases:
                        self.assertIn(phrases[reason], text)
                    else:
                        self.assertIn("UNIQUE-ERROR", text)
        ctx = max_ctx()
        ctx.status.update(reason="restarted", log=[])
        text, _ = ui.render(ui.View("failed"), ctx)
        self.assertEqual(text.count("Send the .ipa again"), 1)
        ctx.status["reason"] = "oom"
        text, _ = ui.render(ui.View("failed"), ctx)
        self.assertIn("Thin to arm64", text)
        ctx.status.update(reason="encrypted", log=["[!] main binary is encrypted"])
        text, _ = ui.render(ui.View("failed"), ctx)
        self.assertIn("main binary is encrypted", text)

    def test_prompts_say_what_to_send(self):
        ctx = max_ctx()
        for code, want in (("k", "photo"), ("l", ".plist file"), ("x", ".entitlements file"),
                           ("n", "Type the new value"), ("v", "Type the new value"),
                           ("b", "Type the new value"), ("m", "Type the new value")):
            text, _ = ui.render(ui.View("prompt", prompt_key=code), ctx)
            with self.subTest(code=code):
                self.assertIn("New", text)
                self.assertIn(want, text)
                self.assertNotIn("Send it as a message", text)
        self.assertTrue(ui.render(ui.View("prompt", prompt_key="k"), ctx)[0].startswith("🖼"))
        self.assertTrue(ui.render(ui.View("prompt", prompt_key="l"), ctx)[0].startswith("📄"))
        self.assertTrue(ui.render(ui.View("prompt", prompt_key="x"), ctx)[0].startswith("🔐"))

    def test_queued_done_kill_copy(self):
        ctx = max_ctx()
        ctx.queue_pos, ctx.queue_total = 1, 3
        self.assertIn("<b>Next up</b> — starting in a moment", ui.render(ui.View("queued"), ctx)[0])
        ctx.queue_pos = 2
        self.assertIn("position 2 of 3", ui.render(ui.View("queued"), ctx)[0])
        ctx.status.update(state="done", size=5 * 1024 * 1024)
        ctx.spec["options"] = {"name": "Hello"}
        text, _ = ui.render(ui.View("done"), ctx)
        self.assertIn("✅ <b>Done</b> in 10m 00s", text)
        self.assertIn("<code>Hello-patched.ipa</code> · 5.0 MB — it's right below.", text)
        labels = [b.text for row in ui.render(ui.View("kill"), ctx)[1].inline_keyboard for b in row]
        self.assertEqual(labels, ["🛑 Yes, stop and delete", "⬅️ Keep going"])
        self.assertNotIn("cyan", ui.render(ui.View("cancelling"), ctx)[0])

    def test_details_copy(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": "Foo.ipa"})
        text, _ = ui.render(ui.View("details"), ctx)
        self.assertIn("Name &amp; icon", text)
        self.assertIn("Name: <code>Foo</code>", text)
        self.assertIn("Min iOS: <i>couldn't read</i>", text)
        self.assertNotIn("unknown", text)
        # The prompt for the same missing value says the same thing, not a code-styled 'unknown'.
        text, _ = ui.render(ui.View("prompt", prompt_key="m"), ctx)
        self.assertIn("Now: <i>couldn't read</i>", text)
        self.assertNotIn("unknown", text)
        text, _ = ui.render(ui.View("prompt", prompt_key="n"), ctx)
        self.assertIn("Now: <code>Foo</code>", text)
        ctx.spec["info"] = {"min_os": "14.0"}
        self.assertIn("Now: <code>14.0</code>", ui.render(ui.View("prompt", prompt_key="m"), ctx)[0])

    def test_copy_never_names_the_tool(self):
        ctx = max_ctx()
        for name in ("adv", "files", "home", "opts", "details"):
            text, _ = ui.render(ui.View(name), ctx)
            self.assertNotIn("cyan file", text, name)
            self.assertNotIn("cyan signs", text, name)
        self.assertIn("applied when the app is signed", ui.render(ui.View("adv"), ctx)[0])

    def test_home_footer_only_with_addons(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": "x.ipa"})
        self.assertNotIn("Send tweaks any time", ui.render(ui.View("home"), ctx)[0])
        ctx.spec["files"] = ["a.dylib"]
        self.assertIn("Send tweaks any time", ui.render(ui.View("home"), ctx)[0])

    def test_arabic_name_in_panel(self):
        name = ui.display_file_name("تطبيق رائع.ipa")
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": name})
        self.assertIn("تطبيق رائع", ui.render(ui.View("home"), ctx)[0])

    def test_home_without_info_and_sparse_ctx(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": "x.ipa"})
        text, _ = ui.render(ui.View("home"), ctx)
        self.assertIn("Couldn't read the app details", text)
        self.assertIn("None yet", text)
        self.assertIn("None — the app will be repacked as is.", text)
        for name in VIEW_NAMES:
            ui.render(ui.View(name), ui.Ctx(job_id=JOB_ID))
        ui.caption(ui.Ctx(job_id=JOB_ID))

    def test_home_while_ipa_is_arriving(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa_name": "big.ipa", "ipa_size": 1024 * 1024 * 1024,
                                          "files": ["a.dylib"]})
        text, kb = ui.render(ui.View("home", notice=ui.notice("added", name="a.dylib", kind="dylib",
                                                              size=10)), ctx)
        self.assertIn("Receiving", text)
        self.assertIn("big.ipa", text)
        self.assertNotIn("Couldn't read the app details", text)
        self.assertNotIn(f"{TAG}:go", callbacks(kb))

    def test_addon_counts_agree(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": "x.ipa", "files": ["a.dylib"],
                                          "icon": "icon.png", "plist": "merge.plist"},
                     limits={"max_files": 20})
        text, kb = ui.render(ui.View("home"), ctx)
        self.assertIn("<b>Add-ons</b> (1 of 20)", text)
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertIn("📎 Add-ons (1)", labels)
        files_text, _ = ui.render(ui.View("files"), ctx)
        self.assertIn("(1 of 20)", files_text)

    def test_icon_hint_points_to_the_button(self):
        t = ui.notice("icon_hint")
        self.assertIn("Name &amp; icon", t)
        self.assertIn("Icon", t)
        self.assertNotIn(".deb", t)

    def test_home_lists_at_most_8(self):
        text, _ = ui.render(ui.View("home"), max_ctx())
        self.assertEqual(text.count("• <code>"), 8)
        self.assertIn("more</i>", text)

    def test_notice_html_kept_raw_escaped(self):
        ctx = max_ctx()
        t, _ = ui.render(ui.View("home", notice=ui.notice("added", name="a.dylib", kind="dylib", size=2048)), ctx)
        self.assertTrue(t.startswith("✅ <i>Added</i> <code>a.dylib</code> · dylib · 2 KB"))
        t, _ = ui.render(ui.View("opts", notice="<i>x</i>"), ctx)
        self.assertIn("&lt;i&gt;x&lt;/i&gt;", t)

    def test_welcome_limits(self):
        t = ui.welcome({"max_upload_mb": 1536, "max_unpacked_mb": 4096, "timeout_min": 10,
                        "max_files": 20, "max_queue": 3, "ttl_min": 60})
        self.assertIn("private iOS app patcher", t)
        self.assertIn("Upload: 1.5 GB per file", t)
        self.assertIn("Unpacked app: 4 GB", t)
        t = ui.welcome({"max_upload_mb": 512, "max_unpacked_mb": 1024})
        self.assertIn("Upload: 512 MB per file", t)
        self.assertIn("Unpacked app: 1 GB", t)
        # Rounded down: a limit just under a whole GB never shows as more than it is.
        t = ui.welcome({"max_upload_mb": 2000, "max_unpacked_mb": 2047})
        self.assertIn("Upload: 1.9 GB per file", t)
        self.assertIn("Unpacked app: 1.9 GB", t)
        t = ui.welcome({"max_upload_mb": 2048, "max_unpacked_mb": 1023})
        self.assertIn("Upload: 2 GB per file", t)
        self.assertIn("Unpacked app: 1023 MB", t)


if __name__ == "__main__":
    unittest.main()
