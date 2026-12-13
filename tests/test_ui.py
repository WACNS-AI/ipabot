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
    from common import commands as cmds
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
    o.update({k: True for k in opt.PLIST_TOGGLES})
    return o


FAKE_FILE_ID = "BQACAgFAKEfileIDdoNotShow"


def lib_items(hostile: str = "", n: int = 20) -> list:
    """A full library with long (or hostile) names, a file_id on each, and two malformed entries."""
    items = [{"id": f"{i:06x}", "name": ((hostile or "L") * 100)[:90] + f"{i:02d}.deb",
              "kind": (hostile or "tweak") * 10, "size": 123456789, "file_id": FAKE_FILE_ID,
              "stored_name": "x.deb", "saved_at": 1.0,
              "cmd": ("t" + "x" * 17 + f"{i:02d}") if i % 3 else (hostile or None)} for i in range(n)]
    return items + [{"id": "ZZZ", "name": "bad id"}, "not a dict"]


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
                  queue_pos=2, queue_total=3, now=1300.0, pending=False, plist_keys=512, ent_keys=40,
                  library=lib_items(hostile))


VIEW_NAMES = ("home", "opts", "adv", "details", "files", "library", "discard", "again", "receiving", "queued", "running",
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
    for lib_id in ("000001", "000000", "abcdef"):  # abcdef: not in the library
        for err in (None, ui.notice("cmd_bad", input=EVIL * 30), EVIL * 100):
            t, kb = ui.render(ui.View("rename", prompt_key=lib_id, error=err, notice=EVIL * 50), ctx)
            out.append((f"rename:{lib_id}", t, kb))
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
        self.assertEqual(callbacks(kb), [f"{TAG}:ra"])
        self.assertLessEqual(len(text), ui.MAX_TEXT)
        self.assertIn("&lt;", text)
        self.assertIn("more</i>", text)
        self.assertIn("Ignore encryption check", text)  # the encrypted hint
        ctx.status["log"] = ["[!] <boom> encrypted"]
        text, _ = ui.render(ui.View("failed"), ctx)
        self.assertIn("&lt;boom&gt;", text)

    def test_no_keyboard_views(self):
        ctx = max_ctx()
        for name in ("receiving", "uploading", "cancelled", "cancelling"):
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
        self.assertTrue({"p", "t", "v", "u", "clr", "rm", "c", "go", "x", "x!", "k", "k!", "ra", "ra!",
                         "sv", "lb", "lr", "lc", "rb"} <= seen, seen)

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
                  ui.notice("icon_hint"), ui.notice("again"), ui.notice("again_missing", names=[EVIL] * 9),
                  ui.notice("again_missing", names=EVIL), ui.notice("again_missing", names=None),
                  ui.notice("again_fetching", n=EVIL, total=EVIL), ui.AGAIN_STALE_ALERT,
                  ui.AGAIN_RECEIVING_ALERT]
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
                self.assertIn("⏱ 5:00 · max 10 min", text)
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
                    self.assertEqual(callbacks(kb), [f"{TAG}:ra"])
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
        self.assertEqual(text.lower().count("send the .ipa again"), 1)  # the hint is in the footer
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
        self.assertIn("↩️ Reply to an .ipa in this chat with a tweak to patch it again.", t)
        self.assertIn("🔁 Tap Patch again on a finished job to reuse its app, tweaks and options.", t)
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


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class PatchAgain(unittest.TestCase):
    def test_done_has_the_button(self):
        for hostile in ("", EVIL):
            ctx = max_ctx(hostile)
            ctx.status.update(state="done", reason="ok")
            text, kb = ui.render(ui.View("done"), ctx)
            self.assertEqual([[b.text for b in row] for row in kb.inline_keyboard], [["🔁 Patch again"]])
            self.assertEqual(callbacks(kb), [f"{TAG}:ra"])
            self.assertIn("<b>Done</b>", text)

    def test_failed_has_the_button_except_rejected(self):
        for reason in ("encrypted", "timeout", "too_big", "oom", "restarted", "nothing_injected", "failed",
                       "weird", None, 5):
            ctx = max_ctx()
            ctx.status["reason"] = reason
            with self.subTest(reason=reason):
                self.assertEqual(callbacks(ui.render(ui.View("failed"), ctx)[1]), [f"{TAG}:ra"])
        ctx = max_ctx()
        ctx.status["reason"] = "rejected"
        self.assertIsNone(ui.render(ui.View("failed"), ctx)[1])

    def test_callbacks_fit_and_parse(self):
        for verb in ("ra", "ra!"):
            data = f"{TAG}:{verb}"
            self.assertLessEqual(len(data.encode("utf-8")), 64)
            self.assertEqual(ui.parse_cb(data), (TAG, verb, []))
            self.assertTrue(ui.valid_args(verb, [], 0))
            self.assertFalse(ui.valid_args(verb, ["1"], 5))
        for bad in (f"{TAG}:ra:1", f"{TAG}:ra:h", f"{TAG}:ra!!", f"{TAG}:raa", "ra", f"{TAG.upper()}:ra"):
            with self.subTest(data=bad):
                self.assertIsNone(ui.parse_cb(bad))

    def test_confirm_view(self):
        ctx = max_ctx()
        text, kb = ui.render(ui.View("again"), ctx)
        self.assertIn("20 add-ons", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:ra!", f"{TAG}:p:h"])
        check_html(self, text, "again")
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa": "app.ipa", "ipa_name": "Foo.ipa"})
        text, _ = ui.render(ui.View("again"), ctx)
        self.assertIn("<code>Foo.ipa</code>)", text)

    def test_notices(self):
        self.assertEqual(ui.notice("again"),
                         "🔁 <i>Same setup as last time — add, remove or swap tweaks, then tap Start.</i>")
        t = ui.notice("again_missing", names=["a.deb"])
        self.assertIn("<code>a.deb</code>", t)
        self.assertIn("send it again", t)
        t = ui.notice("again_missing", names=[f"t{i}.dylib" for i in range(8)])
        self.assertIn("<code>t4.dylib</code> and 3 more", t)
        self.assertNotIn("t5.dylib", t)
        self.assertIn("send them again", t)
        t = ui.notice("again_missing", names=[EVIL])
        check_html(self, t, "again_missing")
        ctx = max_ctx()
        home, _ = ui.render(ui.View("home", notice=ui.notice("again")), ctx)
        self.assertTrue(home.startswith("🔁 <i>Same setup"))

    def test_failed_footer_points_at_the_button(self):
        for reason in ("encrypted", "timeout", "oom", "restarted", "nothing_injected", "failed", None):
            for log in ([], ["[!] something broke"]):
                ctx = max_ctx()
                ctx.status.update(reason=reason, log=log)
                text, kb = ui.render(ui.View("failed"), ctx)
                with self.subTest(reason=reason, log=bool(log)):
                    self.assertTrue(text.endswith(
                        "<i>Files deleted. Tap 🔁 Patch again to retry, or send the .ipa again.</i>"))
                    self.assertEqual(callbacks(kb), [f"{TAG}:ra"])
        ctx = max_ctx()
        ctx.status.update(reason="rejected", log=["[!] bad file"])
        text, kb = ui.render(ui.View("failed"), ctx)
        self.assertTrue(text.endswith("<i>Files deleted. Send the .ipa again to retry.</i>"))
        self.assertNotIn("Patch again", text)
        self.assertIsNone(kb)

    def test_cancelled_after_start_keeps_the_button(self):
        for state in ("queued", "running", "cancelled"):
            ctx = max_ctx()
            ctx.status = {"state": state}
            with self.subTest(state=state):
                self.assertEqual(callbacks(ui.render(ui.View("cancelled"), ctx)[1]), [f"{TAG}:ra"])
        for state in ("staging", "failed", None):  # a discarded staging job has no recipe of its own
            ctx = max_ctx()
            ctx.status = {"state": state}
            with self.subTest(state=state):
                self.assertIsNone(ui.render(ui.View("cancelled"), ctx)[1])

    def test_again_kb(self):
        kb = ui.again_kb(TAG)
        self.assertEqual([[b.text for b in row] for row in kb.inline_keyboard], [["🔁 Patch again"]])
        self.assertEqual(callbacks(kb), [f"{TAG}:ra"])
        self.assertLessEqual(len(kb.inline_keyboard[0][0].callback_data.encode("utf-8")), 64)

    def test_fetching_notice(self):
        t = ui.notice("again_fetching", n=2, total=5)
        self.assertEqual(t, "🔁 <i>Fetching your add-ons again (2 of 5)…</i>")
        self.assertNotIn("Same setup", t)

    def test_stale_alert_is_plain_and_short(self):
        a = ui.AGAIN_STALE_ALERT
        self.assertLessEqual(len(a), 200)
        self.assertNotIn("<", a)
        self.assertIn("Only the latest job can be patched again", a)
        self.assertLessEqual(len(ui.AGAIN_RECEIVING_ALERT), 200)
        self.assertNotIn("<", ui.AGAIN_RECEIVING_ALERT)


def progress_ctx(hostile: str = "", stage: str = "patch", progress=None) -> "ui.Ctx":
    ctx = max_ctx(hostile)
    ctx.status = {"state": "running", "started": 1000.0, "stage": stage,
                  "progress": progress if progress is not None else {}}
    ctx.download = {"got": 210 * ui.MB, "total": 500 * ui.MB}
    ctx.upload_started = 1288.0
    return ctx


HOSTILE_ITEMS = (EVIL * 40, "<script>&amp;" * 30, "\x1b[31mTweak.dylib\x1b[0m", "a\u202eb.dylib",
                 "\ud800bad.dylib", "x" * 5000 + ".dylib", "&" * 200, "", "   ")


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Progress(unittest.TestCase):
    def test_bar_edges(self):
        self.assertEqual(ui.bar(0), "▱" * 10 + " 0%")
        self.assertEqual(ui.bar(42), "▰" * 4 + "▱" * 6 + " 42%")
        self.assertEqual(ui.bar(61), "▰" * 6 + "▱" * 4 + " 61%")
        self.assertEqual(ui.bar(99), "▰" * 9 + "▱" + " 99%")
        self.assertEqual(ui.bar(100), "▰" * 10 + " 100%")
        self.assertEqual(ui.bar(-5), "▱" * 10 + " 0%")
        self.assertEqual(ui.bar(250), "▰" * 10 + " 100%")
        self.assertEqual(ui.bar(50, width=4), "▰▰▱▱ 50%")
        self.assertEqual(ui.bar(50, width=0), ui.bar(50))
        self.assertEqual(ui.bar(50, width="x"), ui.bar(50))
        for bad in (None, "42", 42.0, float("nan"), float("inf"), True, False, [42], {"pct": 1}):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(ui.bar(bad), "")

    def test_running_target_panel(self):
        ctx = progress_ctx(stage="patch", progress={"done": 2, "item": "Tweak.dylib"})
        ctx.spec["options"] = {}
        text, _ = ui.render(ui.View("running"), ctx)
        check_html(self, text, "patch")
        self.assertIn("✅ Checking files", text)
        self.assertIn("✅ Unpacking — 100%", text)
        self.assertIn("▶️ Injecting — 2 done · latest: Tweak.dylib", text)
        self.assertIn("▫️ Packing (compression 6)\n", text)
        self.assertNotIn("Packing (compression 6) —", text)
        # the same m:ss clock as the uploading view
        clock = ui.Ctx(**{**vars(ctx), "now": 1042.0})
        self.assertIn("\n⏱ 0:42 · max 10 min\n", ui.render(ui.View("running"), clock)[0])
        clock.status = {k: v for k, v in ctx.status.items() if k != "started"}
        self.assertIn("\n⏱ 0:00 · max 10 min\n", ui.render(ui.View("running"), clock)[0])

        ctx.status.update(stage="unpack", progress={"pct": 37})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("▶️ Unpacking — ▰▰▰▱▱▱▱▱▱▱ 37%", text)
        self.assertNotIn("100%", text)

        ctx.status.update(stage="pack", progress={"pct": 61})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("✅ Unpacking — 100%", text)
        self.assertIn("▶️ Packing (compression 6) — ▰▰▰▰▰▰▱▱▱▱ 61%", text)
        self.assertIn("✅ Injecting 20 add-ons", text)

        ctx.status.update(stage="check", progress={"pct": 50})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertNotIn("%", text)

        ctx.status.update(stage="patch", progress={"done": 3})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("▶️ Injecting — 3 done\n", text)
        self.assertNotIn("latest", text)

        ctx.status.update(stage="patch", progress={"done": 0, "item": "x.dylib"})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("▶️ Injecting 20 add-ons", text)
        self.assertNotIn("x.dylib", text)

    def test_invalid_progress_ignored(self):
        bads = (None, "50", 5, [1], {"pct": "50"}, {"pct": 50.5}, {"pct": True}, {"pct": -1},
                {"pct": 101}, {"pct": float("nan")}, {"pct": 10 ** 30}, {"done": "2"}, {"done": -3},
                {"done": True}, {"done": 2.0}, {"done": 10 ** 9}, {"item": "lonely.dylib"},
                {"done": None, "item": "x.dylib"})
        for stage in ui.STAGES:
            plain = progress_ctx(stage=stage)
            plain.status.pop("progress")
            want, _ = ui.render(ui.View("running"), plain)
            for bad in bads:
                ctx = progress_ctx(stage=stage, progress=bad)
                if bad is None:
                    ctx.status["progress"] = None
                text, _ = ui.render(ui.View("running"), ctx)
                with self.subTest(stage=stage, bad=repr(bad)):
                    check_html(self, text, repr(bad))
                    self.assertEqual(text, want)
        ctx = progress_ctx(stage="patch", progress={"done": 2, "item": 5})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("▶️ Injecting — 2 done\n", text)

    def test_hostile_items(self):
        for hostile in ("", EVIL, "&", "<"):
            for item in HOSTILE_ITEMS:
                ctx = progress_ctx(hostile, "patch", {"done": 99999, "item": item})
                text, _ = ui.render(ui.View("running"), ctx)
                with self.subTest(hostile=ascii(hostile), item=ascii(item[:20])):
                    check_html(self, text, item[:20])
                    self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                    self.assertNotIn("<script>", text)
                    self.assertNotIn("\u202e", text)
                    self.assertNotIn("\ud800", text)
                    line = next(x for x in text.split("\n") if "Injecting" in x)
                    self.assertIn("99999 done", line)
                    if "latest: " in line:
                        raw = line.split("latest: ", 1)[1]
                        unesc = raw.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
                        self.assertLessEqual(len(unesc), 40)
                    else:
                        self.assertFalse(item.strip())
        ctx = progress_ctx(stage="patch", progress={"done": 1, "item": "x" * 5000 + ".dylib"})
        text, _ = ui.render(ui.View("running"), ctx)
        self.assertIn("…", text)
        self.assertIn(".dylib", text)

    def test_every_view_with_progress_fits(self):
        for hostile in ("", EVIL, "&"):
            for stage in ui.STAGES:
                for prog in ({"pct": 99}, {"done": 99999, "item": EVIL * 50}, {"pct": 0, "done": 1}):
                    ctx = progress_ctx(hostile, stage, prog)
                    for label, text, _kb in every_view(ctx):
                        with self.subTest(hostile=hostile, stage=stage, view=label):
                            check_html(self, text, label)
                            self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)

    def test_receiving(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa_name": "MyApp.ipa", "ipa_size": 500 * ui.MB},
                     download={"got": 210 * ui.MB, "total": 500 * ui.MB})
        text, kb = ui.render(ui.View("receiving"), ctx)
        self.assertIsNone(kb)
        check_html(self, text, "receiving")
        self.assertEqual(text, "📥 <b>Receiving</b> <code>MyApp.ipa</code>\n"
                               "▰▰▰▰▱▱▱▱▱▱ 42% · 210 of 500 MB")
        ctx.download = {"got": 900 * ui.MB, "total": 500 * ui.MB}  # clamped
        text, _ = ui.render(ui.View("receiving"), ctx)
        self.assertIn("100% · 500 of 500 MB", text)
        ctx.download = {"got": 0, "total": 5 * ui.MB}
        text, _ = ui.render(ui.View("receiving"), ctx)
        self.assertIn(" 0% · 0.0 of 5.0 MB", text)
        plain = "📥 <b>Receiving</b> <code>MyApp.ipa</code>\n<i>500 MB — large apps take a moment.</i>"
        for bad in (None, {}, "x", {"got": 1}, {"got": 1, "total": 0}, {"got": -1, "total": 5},
                    {"got": "1", "total": 5}, {"got": 1, "total": "5"}, {"got": 1.5, "total": 5},
                    {"got": True, "total": 5}, {"got": 1, "total": -5}):
            ctx.download = bad
            with self.subTest(bad=repr(bad)):
                self.assertEqual(ui.render(ui.View("receiving"), ctx)[0], plain)
        hostile = ui.Ctx(job_id=JOB_ID, spec={"ipa_name": EVIL * 100}, download={"got": 1, "total": 3})
        text, _ = ui.render(ui.View("receiving", notice=EVIL * 50), hostile)
        check_html(self, text, "hostile receiving")
        self.assertIn("33%", text)

    def test_uploading(self):
        ctx = ui.Ctx(job_id=JOB_ID, spec={"ipa_name": "MyApp.ipa", "options": {}},
                     status={"state": "done", "size": 241 * ui.MB}, now=1012.0, upload_started=1000.0)
        text, kb = ui.render(ui.View("uploading"), ctx)
        self.assertIsNone(kb)
        check_html(self, text, "uploading")
        self.assertIn("📤 <b>Sending</b>", text)
        self.assertIn(" · 241 MB\n⏱ 0:12", text)
        self.assertNotIn("%", text)
        for now, want in ((1000.0, "0:00"), (999.0, "0:00"), (1065.5, "1:05"), (1000.0 + 3723, "1:02:03")):
            ctx.now = now
            self.assertTrue(ui.render(ui.View("uploading"), ctx)[0].endswith(f"⏱ {want}"), now)
        for up, now in ((None, 5.0), ("1", 5.0), (float("nan"), 5.0), (1.0, float("inf")), (True, 5.0)):
            ctx.upload_started, ctx.now = up, now
            text, _ = ui.render(ui.View("uploading"), ctx)
            with self.subTest(up=repr(up), now=repr(now)):
                self.assertNotIn("⏱", text)
                self.assertIn("Big apps can take a minute.", text)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class SmallBatch(unittest.TestCase):
    """Thin recommendation, tweak library, game toggles and the random bundle-id suffix."""

    def plain_ctx(self, files=(), cyan=(), library=None, options=None):
        spec = {"ipa": "app.ipa", "ipa_name": "Game.ipa", "ipa_size": 5 * ui.MB,
                "info": {"name": "Game", "bundle_id": "com.example.game"},
                "files": list(files), "cyan": list(cyan), "options": options or {}}
        return ui.Ctx(job_id=JOB_ID, spec=spec, library=library if library is not None else [])

    def buttons(self, kb):
        return [b.text for row in kb.inline_keyboard for b in row]

    # item 2
    def test_thin_label_recommended_with_tweaks(self):
        for files, want in ((["a.deb"], True), (["a.dylib"], True), (["A.ZIP"], True),
                            ([], False), (["notes.txt"], False)):
            for cyan in ([], ["o.cyan"]):
                ctx = self.plain_ctx(files, cyan)
                labels = self.buttons(ui.render(ui.View("opts"), ctx)[1])
                thin = [t for t in labels if "Thin to arm64" in t]
                with self.subTest(files=files, cyan=cyan):
                    self.assertEqual(len(thin), 1)
                    self.assertEqual("(recommended with tweaks)" in thin[0], want)
                    self.assertEqual(ui.has_tweaks(ctx.spec), want)
        self.assertFalse(ui.has_tweaks({"cyan": ["o.cyan"]}))
        self.assertFalse(ui.has_tweaks(None))

    def test_thin_label_shows_state(self):
        ctx = self.plain_ctx(["a.deb"], options={"thin": True})
        data = callbacks(ui.render(ui.View("opts"), ctx)[1])
        self.assertIn(f"{TAG}:t:q:0", data)
        self.assertIn("✅ Thin to arm64 (recommended with tweaks)",
                      self.buttons(ui.render(ui.View("opts"), ctx)[1]))

    # item 5
    def test_game_section(self):
        self.assertEqual(set(ui.GAME_CODES), {"p", "gm", "fs", "lg"})
        self.assertEqual({ui.toggle_key(c) for c in ui.GAME_CODES}, set(opt.PLIST_TOGGLES))
        ctx = self.plain_ctx()
        text, kb = ui.render(ui.View("opts"), ctx)
        check_html(self, text, "opts")
        self.assertIn("🎮 <b>Game</b>", text)
        data = callbacks(kb)
        for c in ui.GAME_CODES:
            self.assertIn(f"{TAG}:t:{c}:1", data)
            self.assertTrue(ui.valid_args("t", [c, "1"], 0))
        labels = self.buttons(kb)
        for _, _, label in opt.PLIST_TOGGLES.values():
            self.assertIn(f"▫️ {label}", labels)
        ctx.spec["options"] = {"promotion": True, "game_mode": True}
        data = callbacks(ui.render(ui.View("opts"), ctx)[1])
        self.assertIn(f"{TAG}:t:p:0", data)
        self.assertIn(f"{TAG}:t:gm:0", data)
        self.assertIn(f"{TAG}:t:fs:1", data)
        home, _ = ui.render(ui.View("home"), ctx)
        self.assertIn("• 120 Hz (ProMotion)", home)
        self.assertIn("• Game Mode", home)
        self.assertIn("120 Hz (ProMotion), Game Mode", ui.caption(ctx))
        game = [label for _, _, label in opt.PLIST_TOGGLES.values()]
        for plain in (ui._change_plain(opt.clean_options(all_on_options())), opt.change_labels(all_on_options())):
            i = plain.index(game[0])
            self.assertEqual(plain[i:i + 4], game)  # same place as opt.change_labels: before compression
            self.assertTrue(plain[i + 4].startswith("Compression"))
        self.assertIsNone(ui.toggle_key("zz"))
        self.assertIsNone(ui.toggle_key(None))

    # item 3
    def test_save_buttons_bind_name(self):
        ctx = max_ctx()
        _, kb = ui.render(ui.View("files"), ctx)
        names = ctx.spec["files"] + ctx.spec["cyan"]
        svs = [d for d in callbacks(kb) if ":sv:" in d]
        self.assertEqual(len(svs), len(names))
        for d in svs:
            _, verb, (i, h) = ui.parse_cb(d)
            self.assertEqual(verb, "sv")
            self.assertEqual(ui.h4(names[int(i)]), h)
        for row in kb.inline_keyboard[:len(names)]:
            self.assertEqual([b.text for b in row][1], "💾")
        self.assertFalse(ui.valid_args("sv", ["20", "abcd"], 20))
        self.assertTrue(ui.valid_args("sv", ["19", "abcd"], 20))

    def test_library_button_on_home(self):
        ctx = self.plain_ctx()
        self.assertFalse(any("Library" in t for t in self.buttons(ui.render(ui.View("home"), ctx)[1])))
        ctx.library = [{"id": "00ab12", "name": "iGameGod.deb", "kind": "tweak", "size": 1000}]
        kb = ui.render(ui.View("home"), ctx)[1]
        self.assertIn("📚 Library (1)", self.buttons(kb))
        self.assertIn(f"{TAG}:p:b", callbacks(kb))
        ctx.library = lib_items()
        self.assertIn("📚 Library (20)", self.buttons(ui.render(ui.View("home"), ctx)[1]))
        ctx.library = ["junk", {"id": "XYZ"}, None]
        self.assertFalse(any("Library" in t for t in self.buttons(ui.render(ui.View("home"), ctx)[1])))
        ctx.library = None
        self.assertFalse(any("Library" in t for t in self.buttons(ui.render(ui.View("home"), ctx)[1])))

    def test_library_view(self):
        ctx = self.plain_ctx(library=[{"id": "00ab12", "name": "iGameGod.deb", "kind": "tweak",
                                       "size": 2 * ui.MB, "file_id": FAKE_FILE_ID}])
        text, kb = ui.render(ui.View("library"), ctx)
        check_html(self, text, "library")
        self.assertIn("📚 <b>Your library</b> (1 of 20)", text)
        self.assertIn("1. <code>iGameGod.deb</code> — tweak · 2.0 MB", text)  # no cmd yet: no /name
        self.assertEqual(callbacks(kb), [f"{TAG}:lb:00ab12", f"{TAG}:lc:00ab12", f"{TAG}:lr:00ab12",
                                         f"{TAG}:p:h"])
        self.assertEqual(self.buttons(kb), ["➕ iGameGod.deb", "✏️", "🗑", "⬅️ Back"])
        ctx.library[0]["cmd"] = "igg"
        text, _ = ui.render(ui.View("library"), ctx)
        self.assertIn("1. <b>/igg</b> <code>iGameGod.deb</code> — tweak · 2.0 MB", text)
        for bad in ("IGG", "1gg", "g", "a" * 21, "<b>", "igg ", 5, None):
            ctx.library[0]["cmd"] = bad
            with self.subTest(cmd=repr(bad)):
                text, _ = ui.render(ui.View("library"), ctx)
                check_html(self, text, "library bad cmd")
                self.assertIn("1. <code>iGameGod.deb</code>", text)
        ctx.library = []
        text, kb = ui.render(ui.View("library"), ctx)
        self.assertIn("Nothing saved yet", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:h"])
        ctx.library = lib_items(EVIL) + lib_items(n=5)  # more than the cap: only 20 shown
        text, kb = ui.render(ui.View("library"), ctx)
        self.assertIn("(20 of 20)", text)
        self.assertEqual(len([d for d in callbacks(kb) if ":lb:" in d]), 20)

    def test_file_id_never_rendered(self):
        for hostile in ("", EVIL):
            ctx = max_ctx(hostile)
            for name, text, kb in every_view(ctx):
                with self.subTest(view=name):
                    self.assertNotIn(FAKE_FILE_ID, text)
                    self.assertNotIn("file_id", text)
                    for b in (kb.inline_keyboard if kb else []):
                        for btn in b:
                            self.assertNotIn(FAKE_FILE_ID, btn.text + (btn.callback_data or ""))
            self.assertNotIn(FAKE_FILE_ID, ui.caption(ctx))

    def test_library_callbacks(self):
        self.assertEqual(ui.parse_cb(f"{TAG}:lb:00ab12"), (TAG, "lb", ["00ab12"]))
        self.assertEqual(ui.parse_cb(f"{TAG}:lr:ffffff"), (TAG, "lr", ["ffffff"]))
        self.assertEqual(ui.parse_cb(f"{TAG}:sv:3:abcd"), (TAG, "sv", ["3", "abcd"]))
        self.assertEqual(ui.parse_cb(f"{TAG}:rb"), (TAG, "rb", []))
        self.assertEqual(ui.parse_cb(f"{TAG}:p:b"), (TAG, "p", ["b"]))
        self.assertEqual(ui.parse_cb(f"{TAG}:t:gm:1"), (TAG, "t", ["gm", "1"]))
        self.assertEqual(ui.parse_cb(f"{TAG}:lc:00ab12"), (TAG, "lc", ["00ab12"]))
        self.assertTrue(ui.valid_args("lc", ["00ab12"], 0))

        self.assertFalse(ui.valid_args("lc", ["00ab1"], 0))
        self.assertFalse(ui.valid_args("lc", [], 0))
        for bad in ("lc", "lc:abcde", "lc:ABCDEF", "lc:a1b2c3:1", "lc:a1b2c3d", "lc:igg",
                    "lb:abcde", "lb:ABCDEF", "lb:a1b2c3:1", "lb:a1b2c3d", "lb", "lr:abcdeg", "lr",
                    "rb:1", "sv:1", "sv:01:abcd", "sv:1:abcde", "t:gm:2", "t:gmx:1", "p:bb",
                    "rm:123456:abcd", "c:000006", "v:nnnnnn"):
            with self.subTest(data=bad):
                self.assertIsNone(ui.parse_cb(f"{TAG}:{bad}"))
        self.assertFalse(ui.valid_args("lb", ["abc"], 5))
        self.assertTrue(ui.valid_args("lb", ["abc123"], 0))
        self.assertTrue(ui.valid_args("rb", [], 0))

    def test_library_notices(self):
        t = ui.notice("saved", name="iGameGod.deb")
        self.assertEqual(t, "💾 <i>Saved</i> <code>iGameGod.deb</code> <i>to your library</i>")
        self.assertIn("replaced the older one", ui.notice("saved", name="a.deb", replaced=True))
        for kind, kw in (("saved", {"name": EVIL, "replaced": True}), ("lib_dup", {"name": EVIL}),
                         ("lib_removed", {"name": EVIL}), ("lib_full", {"max_items": 20}),
                         ("lib_full", {}), ("lib_failed", {"name": EVIL})):
            t = ui.notice(kind, **kw)
            with self.subTest(kind=kind):
                check_html(self, t, kind)
                self.assertIsInstance(t, ui.Html)
        self.assertIn("20 items", ui.notice("lib_full", max_items=20))
        for a in (ui.LIB_STALE_ALERT, ui.RB_UNKNOWN_ALERT, ui.LIB_SAVE_FAILED_ALERT,
                  ui.LIB_NO_SOURCE_ALERT, ui.LIB_UPDATE_FAILED_ALERT):
            self.assertLessEqual(len(a), 200)
            self.assertNotIn("<", a)
        for a in (ui.LIB_SAVE_FAILED_ALERT, ui.LIB_NO_SOURCE_ALERT, ui.LIB_UPDATE_FAILED_ALERT):
            self.assertTrue(a.startswith("\u26a0\ufe0f "), a)
        self.assertNotIn("later", ui.LIB_NO_SOURCE_ALERT)  # a retry can't help: send the file again
        self.assertEqual(ui.RB_UNKNOWN_ALERT, "Couldn't read the app's bundle ID — type one instead.")

    # item 6
    def test_random_bundle_id(self):
        rid = ui.random_bundle_id("com.example.game")
        self.assertRegex(rid, r"^com\.example\.game\.[a-z0-9]{6}$")
        self.assertEqual(opt.validate_value("bundle_id", rid), rid)
        self.assertEqual(ui.random_bundle_id("com.x", choice=lambda s: s[0]), "com.x.aaaaaa")
        seen = {ui.random_bundle_id("com.example.game") for _ in range(20)}
        self.assertGreater(len(seen), 1)
        for bad in (None, "", "  ", "com..x", "com.x.", "-x", 5, "a" * 155, "bad id"):
            with self.subTest(bad=bad):
                self.assertIsNone(ui.random_bundle_id(bad))

    def test_bundle_prompt(self):
        ctx = self.plain_ctx()
        text, kb = ui.render(ui.View("prompt", prompt_key="b"), ctx)
        check_html(self, text, "prompt b")
        self.assertIn("A new ID installs next to the original. iCloud, Game Center and saved progress "
                      "tied to the old ID won't carry over.", text)
        self.assertIn("🎲 Random suffix", self.buttons(kb))
        self.assertIn(f"{TAG}:rb", callbacks(kb))
        for code in ("n", "v", "m", "k", "l", "x"):
            text, kb = ui.render(ui.View("prompt", prompt_key=code), ctx)
            with self.subTest(code=code):
                self.assertNotIn(f"{TAG}:rb", callbacks(kb))
                self.assertNotIn("Game Center", text)



@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Commands(unittest.TestCase):
    """Library commands: the /cmd in the library, the rename prompt, the /library listing, notices."""

    def lib(self):
        return [{"id": "00ab12", "name": "iGameGod.deb", "kind": "tweak", "size": 2 * ui.MB,
                 "cmd": "igg", "file_id": FAKE_FILE_ID},
                {"id": "00cd34", "name": "Other.dylib", "kind": "dylib", "size": 1000}]

    def ctx(self, library=None):
        spec = {"ipa": "app.ipa", "ipa_name": "Game.ipa", "info": {"bundle_id": "com.example.game"},
                "files": [], "cyan": [], "options": {}}
        return ui.Ctx(job_id=JOB_ID, spec=spec, library=self.lib() if library is None else library)

    def test_item_cmd(self):
        self.assertEqual(ui.item_cmd({"cmd": "igg"}), "igg")
        self.assertEqual(ui.item_cmd({"cmd": "a_1"}), "a_1")
        for bad in ("IGG", "1gg", "g", "a" * 21, "<b>", "igg ", "thin", "go", "library", 5, None):
            with self.subTest(cmd=repr(bad)):
                self.assertIsNone(ui.item_cmd({"cmd": bad}))
        self.assertIsNone(ui.item_cmd("igg"))
        self.assertIsNone(ui.item_cmd(None))

    def test_rename_view(self):
        ctx = self.ctx()
        self.assertIsNone(ui.prompt_code("lc:00ab12"))  # never mistaken for a value prompt
        for key in ("ffffff", None, "", "<b>", 5, "lc:00ab12"):
            with self.subTest(key=repr(key)):
                text, kb = ui.render(ui.View("rename", prompt_key=key, error=EVIL), ctx)
                check_html(self, text, "rename missing")
                self.assertIn("no longer in your library", text)
                self.assertEqual(callbacks(kb), [f"{TAG}:p:b"])

    def test_rename_prompt(self):
        ctx = self.ctx()
        text, kb = ui.render(ui.View("rename", prompt_key="00ab12"), ctx)
        check_html(self, text, "rename")
        self.assertIn("✏️ <b>Rename a command</b>", text)
        self.assertIn("<code>iGameGod.deb</code>", text)
        self.assertIn("Now: <code>/igg</code>", text)
        self.assertIn("Send the new command name.", text)
        self.assertIn("starting with a letter", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:b"])
        self.assertNotIn(FAKE_FILE_ID, text)
        text, _ = ui.render(ui.View("rename", prompt_key="00cd34"), ctx)
        self.assertIn("Now: <i>none yet</i>", text)
        text, kb = ui.render(ui.View("rename", prompt_key="ffffff"), ctx)  # removed meanwhile
        self.assertIn("no longer in your library", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:b"])
        for kind in ("cmd_bad", "cmd_reserved", "cmd_taken"):
            err = ui.notice(kind, input=EVIL * 20)
            text, _ = ui.render(ui.View("rename", prompt_key="00ab12", error=err), ctx)
            with self.subTest(kind=kind):
                check_html(self, text, kind)
                self.assertIn(err, text)
                self.assertNotIn("<b>&", text)

    def test_rename_error_copy(self):
        self.assertIn("2–20 characters", ui.notice("cmd_bad", input="A"))
        self.assertIn("<code>A b</code>", ui.notice("cmd_bad", input=" A b "))
        for typed in ("help", "/help"):
            t = ui.notice("cmd_reserved", input=typed)
            self.assertIn("<code>/help</code>", t)
            self.assertIn("one of the bot's own commands", t)
        self.assertIn("<code>/igg</code> <i>is already used by another item", ui.notice("cmd_taken", input="igg"))
        t = ui.notice("cmd_renamed", cmd="aim", name="Aim.deb")
        self.assertEqual(t, "✏️ <i>Renamed:</i> <code>/aim</code> <i>now adds</i> <code>Aim.deb</code>")

    def test_listing(self):
        t = ui.library_listing(self.lib())
        check_html(self, t, "listing")
        self.assertIn("/igg — <code>iGameGod.deb</code> — tweak · 2.0 MB", t)
        self.assertIn("<i>(no command)</i> <code>Other.dylib</code>", t)
        for name, (_, label) in cmds.OPTION_COMMANDS.items():
            self.assertIn(f"/{name} — {ui.e(label)}", t)
        self.assertIn("↩️ Reply to an .ipa with /igg /thin — combine as many as you like.", t)
        self.assertIn("/go", t)
        self.assertNotIn(FAKE_FILE_ID, t)
        lib = self.lib()
        lib[0]["cmd"] = "aim"
        self.assertIn("Reply to an .ipa with /aim /thin", ui.library_listing(lib))
        for empty in ([], None, "junk", [None, {"id": "bad"}]):
            t = ui.library_listing(empty)
            with self.subTest(lib=repr(empty)):
                check_html(self, t, "empty listing")
                self.assertIn("Nothing saved yet", t)
                self.assertIn("/igg /thin", t)
                self.assertIn("/thin — ", t)

    def test_listing_limits(self):
        for hostile in ("", EVIL, "&", "\U0001F600"):
            lib = lib_items(hostile) + lib_items(hostile, n=5)
            t = ui.library_listing(lib)
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                self.assertLessEqual(ui.ulen(t), ui.MAX_TEXT)
                check_html(self, t, "listing")
                self.assertNotIn(FAKE_FILE_ID, t)
                self.assertIn("(20 of 20 library items)", t)
                self.assertIn("combine as many as you like", t)
                self.assertIn("/noglass", t)

    def test_how_to(self):
        self.assertEqual(ui.howto(), "↩️ Reply to an .ipa with /igg /thin — combine as many as you like.")
        self.assertEqual(ui.howto("thin"), ui.howto())  # reserved: never shown as an example
        self.assertEqual(ui.howto("<b>"), ui.howto())
        self.assertIn("/aim /thin", ui.howto("aim"))
        self.assertIn("/library", ui.welcome({}))

    def test_notices(self):
        t = ui.notice("cmd_unknown", cmds=["foo", "/bar"])
        self.assertIn("<i>I don't know</i> <code>/foo</code> <code>/bar</code>", t)
        self.assertIn("/library", t)
        self.assertEqual(ui.notice("cmd_unknown", names=["foo"]), ui.notice("cmd_unknown", cmds=["foo"]))
        self.assertEqual(ui.notice("cmd_failed", names=["igg"]),
                         "⚠️ <i>Couldn't fetch</i> <code>/igg</code> <i>from your library — send the file again.</i>")
        self.assertIn("Not started", ui.notice("cmd_not_started"))
        self.assertIn("Start patching", ui.notice("cmd_not_started"))
        self.assertEqual(ui.notice("cmd_applied", cmds=["igg", "thin"]),
                         "✅ <i>Applied</i> <code>/igg</code> <code>/thin</code> <i>to your current job.</i>")
        self.assertEqual(ui.notice("cmd_starting", cmds=["igg", "/thin"]),
                         "🚀 <i>Starting with</i> <code>/igg</code> <code>/thin</code><i>…</i>")
        self.assertIn("bundle ID", ui.notice("cmd_no_bundle"))
        self.assertIn("<code>/randomid</code>", ui.notice("cmd_no_bundle"))
        many = [EVIL * 10] * 20
        for kind, kw in (("cmd_unknown", {"cmds": many}), ("cmd_failed", {"cmds": None}),
                         ("cmd_applied", {"cmds": many}), ("cmd_starting", {"cmds": many}),
                         ("cmd_unknown", {"cmds": None}), ("cmd_failed", {}), ("cmd_starting", {}),
                         ("cmd_unknown", {"cmds": "solo"}),
                         ("cmd_failed", {"names": many}), ("cmd_no_bundle", {}), ("cmd_not_started", {}),
                         ("cmd_bad", {"input": EVIL * 30}), ("cmd_reserved", {}), ("cmd_taken", {"input": None}),
                         ("cmd_renamed", {"cmd": EVIL, "name": EVIL}), ("cmd_renamed", {})):
            t = ui.notice(kind, **kw)
            with self.subTest(kind=kind):
                check_html(self, t, kind)
                self.assertIsInstance(t, ui.Html)
                self.assertLessEqual(ui.ulen(t), 1000)
                self.assertNotIn("\u202e", t)
        self.assertIn("and 12 more", ui.notice("cmd_unknown", cmds=many))
        self.assertIn("and 12 more", ui.notice("cmd_failed", names=many))
        # all of them joined (as main.py does) on top of a full home still fits
        joined = ui.Html("\n".join([ui.notice("cmd_applied", cmds=many), ui.notice("cmd_unknown", cmds=many),
                                    ui.notice("cmd_failed", names=many), ui.notice("cmd_no_bundle"),
                                    ui.notice("cmd_not_started")]))
        text, _ = ui.render(ui.View("home", notice=joined), max_ctx(EVIL))
        self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
        check_html(self, text, "home+joined")

    def test_new_notices(self):
        t = ui.notice("cmd_alone", names=["cancel", "library"])
        self.assertIn("<code>/cancel</code> <code>/library</code> <i>only works on its own", t)
        self.assertIn("as soon as everything has arrived", ui.notice("cmd_waiting"))
        self.assertIn("Still receiving", ui.notice("cmd_still_receiving"))
        self.assertNotIn("fix the above", ui.notice("cmd_still_receiving"))
        self.assertEqual(ui.notice("more", n=4), "<i>…and 4 more</i>")
        for kind, kw in (("cmd_alone", {"names": [EVIL * 10] * 20}), ("cmd_alone", {}), ("cmd_waiting", {}),
                         ("cmd_still_receiving", {}), ("more", {"n": EVIL})):
            t = ui.notice(kind, **kw)
            with self.subTest(kind=kind):
                check_html(self, t, kind)
                self.assertIsInstance(t, ui.Html)
                self.assertLessEqual(ui.ulen(t), 1000)

    def test_saved_names_the_command(self):
        t = ui.notice("saved", name="YTLite_5.0.1_iphoneos-arm.deb", cmd="ytlite")
        self.assertIn("<code>/ytlite</code>", t)
        self.assertIn("reply to an .ipa with", t)
        check_html(self, t, "saved")
        t = ui.notice("saved", name="x.deb", replaced=True, cmd="igg")
        self.assertIn("replaced the older one", t)
        self.assertIn("<code>/igg</code>", t)
        for bad in (None, EVIL, "thin", "IGG", 5):  # invalid or reserved: no command shown
            t = ui.notice("saved", name=EVIL, cmd=bad)
            with self.subTest(cmd=repr(bad)):
                check_html(self, t, "saved")
                self.assertNotIn("reply to an .ipa", t)
                self.assertNotIn("<b>&", t)

    def test_home_notice_never_overflows(self):
        # A command message naming all 20 library commands while the disk is low: the same
        # notice 20 times on top of a full home still renders within Telegram's limit.
        low = ui.notice("low_disk", free_gb=1)
        many = [EVIL * 10] * 20
        joined = ui.Html("\n".join([ui.notice("cmd_applied", cmds=many)] + [low] * 20
                                    + [ui.notice("cmd_not_started")]))
        for hostile in ("", EVIL):
            text, _ = ui.render(ui.View("home", notice=joined), max_ctx(hostile))
            with self.subTest(hostile=bool(hostile)):
                self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                check_html(self, text, "home+20 notices")
                self.assertIn("Add-ons", text)
        text, _ = ui.render(ui.View("home", notice=low), max_ctx())
        self.assertIn("low on disk", text)  # a normal notice is kept whole

    def test_lc_callback_fits(self):
        ctx = self.ctx(library=lib_items(EVIL))
        _, kb = ui.render(ui.View("library"), ctx)
        lcs = [d for d in callbacks(kb) if ":lc:" in d]
        self.assertEqual(len(lcs), 20)
        for d in lcs:
            self.assertLessEqual(len(d.encode("utf-8")), 64)
            tag, verb, args = ui.parse_cb(d)
            self.assertEqual((tag, verb), (TAG, "lc"))
            self.assertTrue(ui.valid_args(verb, args, 0))


if __name__ == "__main__":
    unittest.main()
