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


def preset_items(hostile: str = "", n: int = 10) -> list:
    """A full set of presets with long (or hostile) names, every option on, malformed entries."""
    items = [{"id": f"{0xabc000 + i:06x}", "name": ((hostile or "P") * 40)[:30] + f"{i:02d}",
              "cmd": ("p" + "y" * 17 + f"{i:02d}") if i % 3 else (hostile or None),
              "options": all_on_options(name=(hostile or "N") * 64), "file_id": FAKE_FILE_ID,
              "items": [f"{j:06x}" for j in range(20)] + ["ZZZ", 5, FAKE_FILE_ID],
              "bundles": [(hostile or "b") * 150] * 30, "created": 1.0} for i in range(n)]
    return items + [{"id": "ZZZ", "name": "bad id"}, "not a dict", {"id": None}]


def warning_items(hostile: str = "", n: int = 25) -> list:
    """More warnings than shown, with every code, unknown codes, long and hostile fields, junk."""
    codes = list(ui.CHECKS) + ["what<ever>", None, 5]
    out = [{"code": codes[i % len(codes)], "name": ((hostile or "W") * 200) + f"{i}.dylib",
            "detail": "@rpath/" + (hostile or "d") * 200} for i in range(n)]
    return ["junk", None, {"code": "dup"}, {"code": "dup", "name": 5, "detail": ["x"]}] + out


def max_ctx(hostile: str = "", long_amp: bool = False) -> "ui.Ctx":
    """20 add-ons with 100-character names, every option on, a 20x300 log, 10 presets, 20+ warnings."""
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
                 "min_os": (hostile or "1") * 64, "n_ext": 12, "has_watch": True,
                 "known": [(hostile or "K") * 200 + ".framework"] * 3 + ["iGameGod.framework", 5, None],
                 "loose_dylibs": 7},
        "files": files, "cyan": cyan, "icon": "icon.png", "plist": "merge.plist",
        "entitlements": "app.entitlements", "options": all_on_options(),
    }
    status = {"state": "failed", "started": 1000.0, "finished": 1600.0, "size": 900 * 1024 * 1024,
              "error": (hostile or "E") * 400, "reason": "encrypted",
              "log": [(fill[:300]) for _ in range(20)], "warnings": warning_items(hostile)}
    sizes = {n: 123456789 for n in files + cyan}
    limits = {"max_upload_mb": 1536, "max_unpacked_mb": 4096, "timeout_min": 10, "max_files": 20,
              "max_queue": 3, "ttl_min": 60}
    return ui.Ctx(job_id=JOB_ID, spec=spec, status=status, file_sizes=sizes, limits=limits,
                  queue_pos=2, queue_total=3, now=1300.0, pending=False, plist_keys=512, ent_keys=40,
                  library=lib_items(hostile), presets=preset_items(hostile), default_preset="abc001")


VIEW_NAMES = ("home", "opts", "adv", "details", "files", "library", "presets", "preset_name", "discard", "again",
              "receiving", "queued", "running", "cancelling", "kill", "uploading", "done", "failed", "cancelled")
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
    for pid in ("abc001", "abc000", "abcdef", None):  # abcdef: not a preset
        for err in (None, ui.notice("cmd_taken", input=EVIL * 30), EVIL * 100):
            t, kb = ui.render(ui.View("preset_rename", prompt_key=pid, error=err, notice=EVIL * 50), ctx)
            out.append((f"preset_rename:{pid}", t, kb))
    for err in (None, ui.notice("preset_bad_name", input=EVIL * 30), EVIL * 100):
        t, kb = ui.render(ui.View("prompt", prompt_key=ui.PRESET_PROMPT, error=err, notice=EVIL * 50), ctx)
        out.append(("prompt:preset", t, kb))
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
        self.assertIn("<b>Checks</b>: Missing library: ", cap)
        ctx.spec["files"], ctx.spec["cyan"] = ["a.dylib"], []
        ctx.status["warnings"] = []
        cap = ui.caption(ctx)
        self.assertIn("a.dylib", cap)
        self.assertIn("Compression 9", cap)
        self.assertNotIn("to look at", cap)
        self.assertNotIn("<b>Checks</b>", cap)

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
                         "sv", "lb", "lr", "lc", "rb", "ps", "pa", "pd", "px", "pr"} <= seen, seen)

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
               "a1b2c3:ps:1", "a1b2c3:pa", "a1b2c3:pa:abc", "a1b2c3:pd:ABCDEF", "a1b2c3:px:abcdef:1",
               "a1b2c3:pr:abcdeg", "a1b2c3:pa:abcdef0", "a1b2c3:p:t",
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
        self.assertEqual(ui.parse_cb("a1b2c3:p:s"), ("a1b2c3", "p", ["s"]))
        self.assertEqual(ui.parse_cb("a1b2c3:ps"), ("a1b2c3", "ps", []))
        for verb in ("pa", "pd", "px", "pr"):
            self.assertEqual(ui.parse_cb(f"a1b2c3:{verb}:0f9e8d"), ("a1b2c3", verb, ["0f9e8d"]))
            self.assertTrue(ui.valid_args(verb, ["0f9e8d"], 0))
            self.assertFalse(ui.valid_args(verb, ["0f9e8"], 0))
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



def plain_spec(**kw):
    spec = {"ipa": "app.ipa", "ipa_name": "Game.ipa", "ipa_size": 5 * 1024 * 1024,
            "info": {"name": "Game", "bundle_id": "com.example.game", "n_ext": 0},
            "files": [], "cyan": [], "options": {}}
    spec.update(kw)
    return spec


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Checks(unittest.TestCase):
    """Pre-flight: the 'already contains' card line and the checks on Done and in the caption."""

    def ctx(self, warnings=None, **info):
        spec = plain_spec()
        spec["info"].update(info)
        st = {"state": "done", "started": 1.0, "finished": 61.0, "size": 4 * ui.MB}
        if warnings is not None:
            st["warnings"] = warnings
        return ui.Ctx(job_id=JOB_ID, spec=spec, status=st)

    def test_card_line(self):
        text, _ = ui.render(ui.View("home"), self.ctx(known=["iGameGod.framework", "iGameGodLoader.dylib",
                                                             "CydiaSubstrate.framework", "iGameGod"]))
        line = next(x for x in text.split("\n") if "Already contains" in x)
        self.assertIn("iGameGod, iGameGodLoader, CydiaSubstrate", line)
        self.assertEqual(line.count("iGameGod,"), 1)  # deduplicated
        self.assertIn("patching an already-patched app can break it", line)
        self.assertIn("Use the original .ipa if you have it.", line)
        text, _ = ui.render(ui.View("home"), self.ctx(known=["Cephei.framework"], loose_dylibs=2))
        self.assertIn("Cephei, 2 extra .dylib files", text)
        text, _ = ui.render(ui.View("home"), self.ctx(known=[], loose_dylibs=1))
        self.assertIn("Already contains 1 extra .dylib file</b>", text)
        for info in ({}, {"known": []}, {"known": "iGameGod"}, {"known": [5, None, ""]},
                     {"loose_dylibs": 0}, {"loose_dylibs": True}, {"loose_dylibs": "3"}):
            text, _ = ui.render(ui.View("home"), self.ctx(**info))
            with self.subTest(info=repr(info)):
                self.assertNotIn("Already contains", text)

    def test_card_line_hostile(self):
        for hostile in (EVIL, "&", "\U0001F600"):
            text, _ = ui.render(ui.View("home"), self.ctx(known=[hostile * 300 + ".framework"] * 20,
                                                          loose_dylibs=10 ** 6))
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                check_html(self, text, "card")
                line = next(x for x in text.split("\n") if "Already contains" in x)
                self.assertLess(ui.ulen(line), 400)

    def test_done_without_warnings_is_unchanged(self):
        for w in (None, [], "junk", [None, "x", 5]):
            text, kb = ui.render(ui.View("done"), self.ctx(warnings=w))
            with self.subTest(w=repr(w)):
                self.assertNotIn("check", text.lower())
                self.assertNotIn("blockquote", text)
                self.assertEqual(callbacks(kb), [f"{TAG}:ra"])

    def test_done_lists_checks(self):
        ws = [{"code": "missing_dep", "name": "Tweak.dylib", "detail": "@rpath/libfoo.dylib"},
              {"code": "missing_weak", "name": "Tweak.dylib", "detail": "@rpath/libbar.dylib"},
              {"code": "jb_path", "name": "Tweak.dylib", "detail": "/Library/Frameworks/X.framework/X"},
              {"code": "arm64e", "name": "Frameworks/Y.dylib", "detail": ""},
              {"code": "dup", "name": "CydiaSubstrate.framework", "detail": ""},
              {"code": "encrypted", "name": "Z.framework", "detail": ""},
              {"code": "no_arm64", "name": "Old.dylib"},
              {"code": "missing_dep", "name": "Other.dylib", "detail": "@rpath/libfoo.dylib"}]
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=ws))
        check_html(self, text, "done")
        self.assertIn("⚠️ <b>8 checks to look at</b>\n<blockquote expandable>", text)
        self.assertIn("<code>Tweak.dylib</code> needs <code>@rpath/libfoo.dylib</code>", text)
        self.assertIn("<code>Tweak.dylib</code> loads <code>/Library/Frameworks/X.framework/X</code>", text)
        for code, (title, _why, tip) in ui.CHECKS.items():
            with self.subTest(code=code):
                self.assertIn(f"<b>{ui.e(title)}</b>", text)
                self.assertIn(tip, text)
                self.assertEqual(ui.check_hint(code), tip)
        # grouped: one title per code, in CHECKS order
        self.assertEqual(text.count("<b>Missing library</b>"), 1)
        self.assertLess(text.index("Missing library</b>"), text.index("arm64e code</b>"))
        self.assertIn("Thin to arm64", ui.check_hint("arm64e"))
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=ws[:1]))
        self.assertIn("⚠️ <b>1 check to look at</b>", text)
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=[{"code": "new_one", "name": "A"}]))
        self.assertIn("<b>Check</b>", text)
        self.assertIn("<code>A</code>", text)

    def test_arm64e_only_tip(self):
        thin_tip = ui.CHECKS["arm64e"][2]
        only = {"code": "arm64e", "name": "Frameworks/X.dylib", "detail": ui.ARM64E_ONLY}
        fat = {"code": "arm64e", "name": "Frameworks/Y.dylib", "detail": ""}
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=[only]))
        check_html(self, text, "done")
        self.assertIn("<code>Frameworks/X.dylib</code> — <code>no arm64 build</code>", text)
        self.assertIn(f"💡 {ui.ARM64E_ONLY_TIP}", text)
        self.assertNotIn("Thin to arm64", text)
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=[fat]))
        self.assertIn(f"💡 {thin_tip}", text)
        self.assertNotIn("Thin can't fix", text)
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=[fat, only]))
        check_html(self, text, "done")
        self.assertIn(thin_tip, text)
        self.assertIn("Thin can't fix files with no arm64 build", text)
        # the bot's copy of the worker's detail string stays in step
        try:
            from worker import preflight
        except ImportError:  # pragma: no cover
            return
        self.assertEqual(ui.ARM64E_ONLY, preflight.ARM64E_ONLY)

    def test_cut_checks_by_check_not_by_line(self):
        # escape-heavy names: not all 20 checks fit, so the list is cut per check
        codes = list(ui.CHECKS)
        ws = [{"code": codes[i % len(codes)], "name": "&<" * 30, "detail": "&<" * 30} for i in range(20)]
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=ws))
        self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
        check_html(self, text, "done")
        self.assertIn("20 checks to look at", text)
        quote = text.split("<blockquote expandable>", 1)[1].split("</blockquote>", 1)[0]
        lines = quote.split("\n")
        m = re.fullmatch(r"<i>…and (\d+) more checks?</i>", lines[-1])
        self.assertIsNotNone(m, lines[-1])
        shown = sum(1 for x in lines if x.startswith("• "))
        self.assertGreater(shown, 0)
        self.assertEqual(shown + int(m.group(1)), 20)
        # every title shown is followed by at least one of its items
        titles = {f"<b>{ui.e(t)}</b>" for t, _w, _h in list(ui.CHECKS.values()) + [ui._OTHER_CHECK]}
        for i, x in enumerate(lines[:-1]):
            if any(x.startswith(t + " — ") for t in titles):
                with self.subTest(title=x):
                    self.assertTrue(lines[i + 1].startswith("• "))
        # nothing hidden: no marker
        text, _ = ui.render(ui.View("done"), self.ctx(warnings=ws[:3]))
        self.assertNotIn("more check", text)
        self.assertEqual(ui._more_checks(1), "<i>…and 1 more check</i>")

    def test_fit_checks_small_rooms(self):
        ws = [{"code": "dup", "name": "a" * 50, "detail": ""}, {"code": "dup", "name": "b" * 50, "detail": ""},
              {"code": "arm64e", "name": "c", "detail": ""}]
        every = ui._fit_checks(ws, 10 ** 6)
        for room in range(0, sum(ui.ulen(x) + 1 for x in every) + 2):
            kept = ui._fit_checks(ws, room)
            with self.subTest(room=room):
                self.assertLessEqual(sum(ui.ulen(x) for x in kept) + max(len(kept) - 1, 0), room)
                if kept and kept != every:
                    shown = sum(1 for x in kept if x.startswith("• "))
                    self.assertGreater(shown, 0)
                    self.assertEqual(kept[-1], ui._more_checks(3 - shown))

    def test_hint_answers_check_codes(self):
        self.assertIn("Ignore encryption check", ui.hint("encrypted"))  # the failure reason wins
        self.assertIn("decrypted", ui.check_hint("encrypted"))
        self.assertEqual(ui.hint("missing_dep"), ui.CHECKS["missing_dep"][2])
        self.assertEqual(ui.check_hint(None), ui.check_hint("nope"))

    def test_warnings_whitelist(self):
        ws = ui.warnings_of({"warnings": warning_items(EVIL, n=40)})
        self.assertEqual(len(ws), ui.MAX_WARNINGS)
        for w in ws:
            self.assertEqual(set(w), {"code", "name", "detail"})
            self.assertIn(w["code"], list(ui.CHECKS) + ["other"])
            self.assertLessEqual(len(w["name"]), 60)
            self.assertLessEqual(len(w["detail"]), 60)
        self.assertEqual(ui.warnings_of({"warnings": [{"code": "dup", "name": 5}]})[0]["name"], "a file")
        for st in (None, {}, {"warnings": "x"}, {"warnings": {"a": 1}}, "junk"):
            self.assertEqual(ui.warnings_of(st), [])

    def test_twenty_hostile_warnings_fit(self):
        for hostile in ("", EVIL, "&", "<", "\U0001F600"):
            ctx = max_ctx(hostile)
            ctx.status["state"] = "done"
            text, _ = ui.render(ui.View("done", notice=EVIL * 50), ctx)
            cap = ui.caption(ctx)
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                check_html(self, text, "done")
                self.assertIn("20 checks to look at", text)
                self.assertLessEqual(ui.ulen(cap), ui.MAX_CAPTION)
                check_html(self, cap, "caption")
                self.assertIn("20 checks to look at", cap)

    def test_caption_checks(self):
        ws = [{"code": "arm64e", "name": "Y.dylib"}, {"code": "missing_dep", "name": "T.dylib",
                                                       "detail": "@rpath/a.dylib"}]
        cap = ui.caption(self.ctx(warnings=ws))
        check_html(self, cap, "caption")
        self.assertIn("⚠️ <b>2 checks to look at</b>", cap)
        self.assertIn("<b>Checks</b>: Missing library: T.dylib; arm64e code: Y.dylib</blockquote>", cap)
        cap0 = ui.caption(self.ctx(warnings=[]))
        self.assertNotIn("Checks", cap0)
        self.assertEqual(cap0, ui.caption(self.ctx()))

    def test_done_above_carries_the_checks(self):
        # the last-resort message when no panel edit worked: the caption points at these details
        for w in (None, [], "junk"):
            self.assertEqual(ui.done_above(self.ctx(warnings=w)), ui.DONE_ABOVE)
        text = ui.done_above(self.ctx(warnings=[{"code": "arm64e", "name": "Y.dylib"}]))
        self.assertTrue(text.startswith(ui.DONE_ABOVE + "\n\n"))
        self.assertIn("1 check to look at", text)
        for hostile in ("", EVIL, "&", "\U0001F600"):
            ctx = max_ctx(hostile)
            text = ui.done_above(ctx)
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                check_html(self, text, "done_above")
                self.assertIn("20 checks to look at", text)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Presets(unittest.TestCase):
    """Presets: the home button, Save in Options, the presets view, prompts, notices, /library."""

    def lib(self):
        return [{"id": "00ab12", "name": "iGameGod.deb", "kind": "tweak", "size": 2 * ui.MB, "cmd": "igg",
                 "file_id": FAKE_FILE_ID}]

    def presets(self):
        return [{"id": "0a0a0a", "name": "Game  setup", "cmd": "gamer", "file_id": FAKE_FILE_ID,
                 "options": {"thin": True, "promotion": True, "bogus": 1},
                 "items": ["00ab12", "ffffff"], "bundles": ["com.example.game"], "created": 1.0},
                {"id": "0b0b0b", "name": "Plain", "options": {}, "items": [], "bundles": []}]

    def ctx(self, presets=None, default=None, **spec):
        return ui.Ctx(job_id=JOB_ID, spec=plain_spec(**spec), library=self.lib(),
                      presets=self.presets() if presets is None else presets, default_preset=default)

    def test_home_button(self):
        for presets, label in ((None, "⭐ Presets (2)"), ([], "⭐ Presets (0)"),
                               (preset_items(EVIL), "⭐ Presets (10)")):
            _, kb = ui.render(ui.View("home"), self.ctx(presets=presets))
            btn = {b.text: b.callback_data for row in kb.inline_keyboard for b in row}
            with self.subTest(n=label[-3:-1]):
                self.assertEqual(btn.get(label), f"{TAG}:p:s")

    def test_save_in_options(self):
        _, kb = ui.render(ui.View("opts"), self.ctx())
        btn = {b.text: b.callback_data for row in kb.inline_keyboard for b in row}
        self.assertEqual(btn["⭐ Save as preset"], f"{TAG}:ps")
        self.assertEqual(kb.inline_keyboard[-1][0].callback_data, f"{TAG}:p:h")

    def test_presets_view(self):
        text, kb = ui.render(ui.View("presets"), self.ctx(default="0a0a0a"))
        check_html(self, text, "presets")
        self.assertIn("⭐ <b>Your presets</b> (2 of 10)", text)
        self.assertIn("1. ★ <b>/gamer</b> <b>Game setup</b> — <i>Thin to arm64, 120 Hz (ProMotion) · "
                      "2 add-ons: iGameGod.deb · for 1 app</i>", text)
        self.assertIn("2. <b>Plain</b> — <i>no changes</i>", text)
        self.assertNotIn(FAKE_FILE_ID, text)
        self.assertEqual([[b.callback_data for b in row] for row in kb.inline_keyboard],
                         [[f"{TAG}:pa:0a0a0a", f"{TAG}:pd:0a0a0a", f"{TAG}:pr:0a0a0a", f"{TAG}:px:0a0a0a"],
                          [f"{TAG}:pa:0b0b0b", f"{TAG}:pd:0b0b0b", f"{TAG}:pr:0b0b0b", f"{TAG}:px:0b0b0b"],
                          [f"{TAG}:p:h"]])
        self.assertEqual([b.text for b in kb.inline_keyboard[0]], ["⭐ Game setup", "★", "✏️", "🗑"])
        self.assertEqual(kb.inline_keyboard[1][1].text, "☆")
        text, kb = ui.render(ui.View("presets"), self.ctx(presets=[None, {"id": "x"}]))
        self.assertIn("No presets yet", text)
        self.assertIn("Save as preset", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:h"])

    def test_presets_view_limits(self):
        for hostile in ("", EVIL, "&", "\U0001F600"):
            ctx = max_ctx(hostile)
            text, kb = ui.render(ui.View("presets", notice=EVIL * 50), ctx)
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                check_html(self, text, "presets")
                self.assertNotIn(FAKE_FILE_ID, text)
                self.assertEqual(len(kb.inline_keyboard), 11)  # 10 presets (junk dropped) + Back
                for d in callbacks(kb):
                    self.assertLessEqual(len(d.encode("utf-8")), 64)
                    self.assertIsNotNone(ui.parse_cb(d))
                for row in kb.inline_keyboard:
                    self.assertLessEqual(len(row[0].text), 2 + ui.PRESET_NAME_MAX)

    def test_preset_buttons_tell_presets_apart(self):
        # names up to PRESET_NAME_MAX are shown whole, so two that share their start differ
        ps = [{"id": "0c0c0c", "name": "Free Fire no recoil v1", "options": {}, "items": [], "bundles": []},
              {"id": "0d0d0d", "name": "Free Fire no recoil v2", "options": {}, "items": [], "bundles": []},
              {"id": "0e0e0e", "name": "X" * ui.PRESET_NAME_MAX, "options": {}, "items": [], "bundles": []}]
        _, kb = ui.render(ui.View("presets"), self.ctx(presets=ps))
        labels = [row[0].text for row in kb.inline_keyboard[:3]]
        self.assertEqual(labels, ["⭐ Free Fire no recoil v1", "⭐ Free Fire no recoil v2",
                                  "⭐ " + "X" * ui.PRESET_NAME_MAX])
        # a longer stored name is cut in the middle: its distinguishing end is kept
        ps = [{"id": "0c0c0c", "name": "A" * 40 + " v1", "options": {}, "items": [], "bundles": []},
              {"id": "0d0d0d", "name": "A" * 40 + " v2", "options": {}, "items": [], "bundles": []}]
        _, kb = ui.render(ui.View("presets"), self.ctx(presets=ps))
        a, b = kb.inline_keyboard[0][0].text, kb.inline_keyboard[1][0].text
        self.assertNotEqual(a, b)
        self.assertTrue(a.endswith("v1") and b.endswith("v2"))
        self.assertLessEqual(len(a), 2 + ui.PRESET_NAME_MAX)

    def test_presets_footer_matches_the_star_buttons(self):
        text, kb = ui.render(ui.View("presets"), self.ctx())  # no default: every row shows ☆
        self.assertEqual({row[1].text for row in kb.inline_keyboard[:-1]}, {"☆"})
        self.assertIn("☆ to make it your default", text)
        self.assertNotIn("★ to make it your default", text)
        self.assertIn("tap ★ again to turn that off", text)

    def test_name_prompt(self):
        ctx = self.ctx(options={"thin": True})
        a = ui.render(ui.View("preset_name"), ctx)
        b = ui.render(ui.View("prompt", prompt_key=ui.PRESET_PROMPT), ctx)
        self.assertEqual(a[0], b[0])
        text, kb = a
        check_html(self, text, "name prompt")
        self.assertIn("⭐ <b>Save as preset</b>", text)
        self.assertIn("Options: <i>Thin to arm64</i>", text)
        self.assertIn("<code>com.example.game</code>", text)
        self.assertIn("Send a name for it.", text)
        self.assertIn("1–24 characters", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:o"])
        self.assertIsNone(ui.prompt_code(ui.PRESET_PROMPT))  # never mistaken for a value prompt
        err = ui.notice("preset_bad_name", input=EVIL * 10)
        text, _ = ui.render(ui.View("preset_name", error=err), ctx)
        check_html(self, text, "name prompt error")
        self.assertIn(err, text)

    def test_rename_prompt(self):
        ctx = self.ctx()
        text, kb = ui.render(ui.View("preset_rename", prompt_key="0a0a0a"), ctx)
        check_html(self, text, "rename")
        self.assertIn("✏️ <b>Rename a preset's command</b>", text)
        self.assertIn("⭐ <b>Game setup</b>", text)
        self.assertIn("Now: <code>/gamer</code>", text)
        self.assertIn("Send the new command name.", text)
        self.assertEqual(callbacks(kb), [f"{TAG}:p:s"])
        text, _ = ui.render(ui.View("preset_rename", prompt_key="0b0b0b"), ctx)
        self.assertIn("Now: <i>none yet</i>", text)
        for key in ("ffffff", None, "", "<b>", 5):
            text, kb = ui.render(ui.View("preset_rename", prompt_key=key, error=EVIL), ctx)
            with self.subTest(key=repr(key)):
                check_html(self, text, "rename missing")
                self.assertIn("no longer exists", text)
                self.assertEqual(callbacks(kb), [f"{TAG}:p:s"])

    def test_clean_name(self):
        self.assertEqual(ui.clean_preset_name("  My   game\t setup "), "My game setup")
        self.assertEqual(ui.clean_preset_name("x" * 24), "x" * 24)
        self.assertEqual(ui.clean_preset_name("a\u202eb"), "ab")
        for bad in ("", "   ", "x" * 25, None, 5, "\u202e\x00"):
            with self.subTest(bad=repr(bad)):
                self.assertIsNone(ui.clean_preset_name(bad))

    def test_summary(self):
        p = self.presets()[0]
        self.assertEqual(ui.preset_summary(p, self.lib()),
                         "Thin to arm64, 120 Hz (ProMotion) · 2 add-ons: iGameGod.deb · for 1 app")
        self.assertEqual(ui.preset_summary(p), "Thin to arm64, 120 Hz (ProMotion) · 2 add-ons · for 1 app")
        p["labels"] = {"ffffff": "Kept.dylib", "00ab12": "Old name.deb"}
        self.assertEqual(ui.preset_summary(p, self.lib()),
                         "Thin to arm64, 120 Hz (ProMotion) · 2 add-ons: iGameGod.deb, Kept.dylib · for 1 app")
        p["labels"] = {"ffffff": EVIL * 50}
        self.assertLess(len(ui.preset_summary(p, [])), 200)
        for junk in (None, "x", {}, {"options": "x", "items": "y", "bundles": 5, "labels": 5}):
            self.assertEqual(ui.preset_summary(junk), "no changes")

    def test_notices(self):
        n = ui.notice
        t = n("preset_saved", name="Game", cmd="game", bundle="com.example.game",
              not_saved=["a.deb", "b.dylib"])
        self.assertIn("⭐ <i>Saved preset</i> <b>Game</b> — <code>/game</code> <i>applies it</i>", t)
        self.assertIn("<code>com.example.game</code>", t)
        self.assertIn("<i>Not saved:</i> <code>a.deb</code>, <code>b.dylib</code> — <i>save them to</i> 📚", t)
        t = n("preset_saved", name="Game", cmd="thin", replaced=True)
        self.assertNotIn("/thin", t)  # a reserved name is never offered
        self.assertIn("replaced the older one", t)
        self.assertNotIn("Not saved", t)
        self.assertEqual(n("preset_applied", name="Game"), "⭐ <i>Applied</i> <b>Game</b>")
        self.assertEqual(n("preset_applied", name="Game", why="bundle"),
                         "⭐ <i>Applied</i> <b>Game</b> — <i>your preset for this game</i>")
        self.assertEqual(n("preset_applied", name="Game", why="default"),
                         "⭐ <i>Applied your default preset</i> <b>Game</b>")
        self.assertIn("<i>Couldn't add</i> <code>a.deb</code>", n("preset_applied", name="G", missing=["a.deb"]))
        self.assertIn("1 add-on of it couldn't be added", n("preset_applied", name="G", missing=1))
        self.assertNotIn("⚠️", n("preset_applied", name="G", missing=0))
        self.assertIn("is now your default", n("preset_default", name="G", on=True))
        self.assertIn("no longer your default", n("preset_default", name="G", on=False))
        self.assertEqual(n("preset_deleted", name="G"), "🗑 <i>Deleted preset</i> <b>G</b>")
        self.assertIn("10 presets", n("preset_full", max_items=10))
        self.assertIn("1–24 characters", n("preset_bad_name", input=""))
        self.assertIn("<code>xx</code>", n("preset_bad_name", input="xx"))
        self.assertIn("Nothing to save", n("preset_empty"))
        self.assertEqual(n("preset_renamed", cmd="aim", name="G"),
                         "✏️ <i>Renamed:</i> <code>/aim</code> <i>now applies</i> <b>G</b>")
        self.assertIn("or preset", n("cmd_taken", input="igg"))
        with self.assertRaises(ValueError):
            n("preset_nope")

    def test_notices_hostile(self):
        many = [EVIL * 30] * 30
        for kind, kw in (("preset_saved", dict(name=EVIL * 30, cmd=EVIL, bundle=EVIL * 60, not_saved=many)),
                         ("preset_applied", dict(name=EVIL * 30, why=EVIL, missing=many)),
                         ("preset_default", dict(name=EVIL * 30, on=True)),
                         ("preset_deleted", dict(name=EVIL * 30)),
                         ("preset_full", dict(max_items=EVIL)),
                         ("preset_bad_name", dict(input=EVIL * 30)),
                         ("preset_renamed", dict(cmd=EVIL * 30, name=EVIL * 30))):
            t = ui.notice(kind, **kw)
            with self.subTest(kind=kind):
                self.assertIsInstance(t, ui.Html)
                check_html(self, t, kind)
                self.assertLess(ui.ulen(t), 1200)
                text, _ = ui.render(ui.View("home", notice=t), max_ctx(EVIL))
                self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)

    def test_alerts_plain(self):
        for a in (ui.PRESET_STALE_ALERT, ui.PRESET_UPDATE_FAILED_ALERT):
            self.assertNotIn("<", a)
            self.assertLessEqual(len(a), 200)

    def test_listing(self):
        t = ui.library_listing(self.lib(), self.presets())
        check_html(self, t, "listing")
        self.assertIn("⭐ <b>Presets</b> (2 of 10)", t)
        self.assertIn("/gamer — <b>Game setup</b> — <i>Thin to arm64, 120 Hz (ProMotion) · 2 add-ons: "
                      "iGameGod.deb · for 1 app</i>", t)
        self.assertIn("<i>(no command)</i> <b>Plain</b>", t)
        self.assertLess(t.index("/igg — "), t.index("⭐ <b>Presets</b>"))
        self.assertLess(t.index("⭐ <b>Presets</b>"), t.index("⚙️ <b>Options</b>"))
        self.assertNotIn(FAKE_FILE_ID, t)
        self.assertNotIn("⭐ <b>Presets</b>", ui.library_listing(self.lib()))
        self.assertEqual(ui.library_listing(self.lib()), ui.library_listing(self.lib(), []))

    def test_listing_limits(self):
        for hostile in ("", EVIL, "&", "\U0001F600"):
            t = ui.library_listing(lib_items(hostile), preset_items(hostile))
            with self.subTest(hostile=hostile.encode("unicode_escape").decode("ascii")):
                self.assertLessEqual(ui.ulen(t), ui.MAX_TEXT)
                check_html(self, t, "listing")
                self.assertNotIn(FAKE_FILE_ID, t)
                self.assertIn("(10 of 10)", t)
                self.assertIn("/noglass", t)
                self.assertIn("combine as many as you like", t)



def btn_texts(kb):
    return [] if kb is None else [b.text for row in kb.inline_keyboard for b in row]


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class FeatureHiding(unittest.TestCase):
    """Ctx.features hides what a user can't use (cosmetic; main.py enforces). None = everything."""

    def all_data(self, ctx):
        out = []
        for label, t, kb in every_view(ctx):
            if label.startswith("again"):  # the Patch again confirm: only after ra, which main.py gates
                continue
            out += [b.callback_data for row in (kb.inline_keyboard if kb else []) for b in row
                    if not b.text.startswith("\u2b05")]  # Back buttons only navigate
        return out

    def test_none_means_every_feature(self):
        ctx = max_ctx()
        self.assertIsNone(ctx.features)
        data = self.all_data(ctx)
        for verb in (":ps", ":rb", ":ra", ":sv:", ":lc:", ":pr:", ":u:k", ":u:l", ":c:", ":t:p:", ":v:n"):
            self.assertTrue(any(verb in d or d.endswith(verb) for d in data), verb)

    def test_nothing_allowed_hides_every_feature_button(self):
        ctx = max_ctx()
        ctx.features = frozenset()
        data = self.all_data(ctx)
        tag = ui.tag_of(JOB_ID)
        bad = [d for d in data if any(d.startswith(f"{tag}:{v}") for v in (
            "ps", "rb", "ra", "sv:", "lc:", "pr:", "u:k", "u:l", "u:x", "c:", "t:", "v:", "p:b", "p:s",
            "p:o", "p:d", "p:a", "lb:", "pa:"))]
        # the library and presets views stay reachable only by a stale button: their ➕/⭐ apply
        # buttons are checked by main.py, so only the entry buttons on home must be gone
        bad = [d for d in bad if not d.startswith((f"{tag}:lb:", f"{tag}:pa:"))]
        self.assertEqual(bad, [])
        t, kb = ui.render(ui.View("home"), ctx)
        self.assertIn(f"{tag}:go", callbacks(kb))
        self.assertIn(f"{tag}:p:f", callbacks(kb))
        self.assertIn(f"{tag}:x", callbacks(kb))
        for name in ("done", "failed", "cancelled"):
            st = dict(ctx.status, state="cancelled" if name == "cancelled" else ctx.status.get("state"),
                      reason="timeout")
            t, kb = ui.render(ui.View(name), ui.Ctx(job_id=JOB_ID, spec=ctx.spec, status=st, features=frozenset()))
            self.assertIsNone(kb, name)
            self.assertNotIn("Patch again", t, name)
        self.assertIsNone(ui.again_kb(tag, frozenset()))
        self.assertIsNotNone(ui.again_kb(tag, frozenset({"again"})))

    def test_each_feature_alone(self):
        tag = ui.tag_of(JOB_ID)
        expect = {"basic": ":t:e:", "game": ":t:p:", "advanced": ":c:", "plists": ":u:l",
                  "icon": ":u:k", "edits": ":v:n", "presets": ":ps", "library": ":sv:", "again": ":ra"}

        def has(needle, d):
            return d.endswith(needle) if needle in (":ra", ":ps") else needle in d
        for code, needle in expect.items():
            ctx = max_ctx()
            ctx.features = frozenset({code})
            data = self.all_data(ctx)
            self.assertTrue(any(has(needle, d) for d in data), code)
            for other, n2 in expect.items():
                if other != code:
                    self.assertFalse(any(has(n2, d) for d in data), (code, other))
            for d in data:
                self.assertTrue(d.startswith(tag + ":"))

    def test_option_mapping_matches_access(self):
        from bot import access
        ctx = max_ctx()
        ctx.features = frozenset({"basic"})
        t, kb = ui.render(ui.View("opts"), ctx)
        codes = {d.split(":")[2] for d in callbacks(kb) if ":t:" in d}
        self.assertEqual({ui.toggle_key(c) for c in codes}, set(opt.TOGGLES) - {"remove_encrypted"})
        self.assertTrue(all(access.feature_of_option(ui.toggle_key(c)) == "basic" for c in codes))
        self.assertNotIn("Game", t)

    def test_hidden_views_stay_valid(self):
        for feats in (frozenset(), frozenset({"tweaks"}), frozenset({"library", "commands"})):
            for hostile in ("", EVIL):
                ctx = max_ctx(hostile)
                ctx.features = feats
                for label, t, kb in every_view(ctx):
                    self.assertLessEqual(ui.ulen(t), ui.MAX_TEXT, label)
                    check_html(self, t, label)
                    for d in callbacks(kb):
                        self.assertIsNotNone(ui.parse_cb(d), d)

    def test_library_listing_filters_options(self):
        full = ui.library_listing(lib_items(), preset_items())
        none = ui.library_listing(lib_items(), preset_items(), features=frozenset())
        self.assertIn("/thin", full)
        self.assertNotIn("/thin", none)  # neither the option command nor the how-to
        self.assertNotIn("/120hz", none)
        self.assertNotIn("Presets</b> (", none)
        only = ui.library_listing(lib_items(), preset_items(), features=frozenset({"game", "presets"}))
        self.assertIn("/120hz", only)
        self.assertNotIn("/thin", only)
        self.assertIn("Presets</b> (", only)


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class WelcomeAndRefusals(unittest.TestCase):
    def test_owner_welcome_unchanged_shape(self):
        t = ui.welcome({})
        self.assertIn("/library", t)
        self.assertNotIn("Your limits", t)
        self.assertIn("Queue: 3 jobs, one per user", t)

    def test_tier_welcome(self):
        from bot import access
        lim = access.Limits(upload=512 * ui.MB, daily=5, staging=1, addons=4, priority=1, queue=3)
        t = ui.welcome({}, tier=lim, jobs_today=2, extra=EVIL * 300, features=frozenset({"tweaks"}),
                       maintenance=EVIL * 200)
        check_html(self, t)
        self.assertLessEqual(ui.ulen(t), ui.MAX_TEXT)
        for s in ("512 MB per file", "5 per day (3 left today)", "4 per job", "Maintenance", "00:00 UTC"):
            self.assertIn(s, t)
        self.assertNotIn("/library", t)
        self.assertNotIn("Patch again", t)
        self.assertNotIn(".plist</code>", t)
        self.assertNotIn(BIDI[0], t)
        worst = ui.welcome({k: 10 ** 9 for k in ("max_upload_mb", "max_unpacked_mb", "timeout_min", "max_files",
                                                  "max_queue", "ttl_min")},
                           tier=access.Limits(upload=1 << 40, daily=1000, staging=5, addons=10 ** 6, priority=1,
                                              queue=3),
                           jobs_today=0, extra="&" * 500 + "\n" * 30, maintenance="&\n" * 150)
        check_html(self, worst)
        self.assertLessEqual(ui.ulen(worst), ui.MAX_TEXT - 300)
        t = ui.welcome({}, tier={"upload": 2 * 1024 * ui.MB, "daily": 0, "addons": 0}, jobs_today=9)
        self.assertIn("no daily limit", t)
        self.assertIn("2 GB per file", t)
        self.assertIn("Your limits", t)
        self.assertEqual(ui.welcome({}, extra="   "), ui.welcome({}))

    def test_refusals(self):
        for kind, kw in (("feature_off", {"features": ["tweaks", "icon", "zzz<b>"]}),
                         ("feature_off", {"features": frozenset({"again"})}),
                         ("daily_limit", {"limit": 5, "now": 86400 * 3 + 3600}),
                         ("daily_limit", {"limit": "x"}),
                         ("staging_limit", {"n": 2}), ("maintenance", {"text": EVIL * 200}),
                         ("maintenance", {}), ("one_job", {}), ("queue_limit", {}),
                         ("addon_limit", {"max_files": 4})):
            h = ui.notice(kind, **kw)
            self.assertIsInstance(h, ui.Html)
            check_html(self, h, kind)
            self.assertLessEqual(ui.ulen(h), 1500)
            a = ui.refusal_alert(kind, **kw)
            self.assertLessEqual(len(a), 200)
            self.assertNotIn("\n", a)
            for ch in BIDI:
                self.assertNotIn(ch, a)
        self.assertIn("23h 00m", ui.notice("daily_limit", limit=5, now=86400 * 3 + 3600))
        # as one-time notices on a full panel (cut by whole lines): still valid HTML
        multi = ("line " + EVIL + "\n") * 40 + "&" * 300
        for kind, kw in (("maintenance", {"text": multi}), ("feature_off", {"features": list(ui.access.FEATURES)}),
                         ("daily_limit", {"limit": 5, "now": 1}), ("staging_limit", {"n": 1}),
                         ("one_job", {}), ("queue_limit", {}), ("addon_limit", {"max_files": 20})):
            for name in ("home", "opts", "files", "done", "queued"):
                t, _ = ui.render(ui.View(name, notice=ui.notice(kind, **kw)), max_ctx(EVIL))
                check_html(self, t, f"{kind}:{name}")
                self.assertLessEqual(ui.ulen(t), ui.MAX_TEXT)
        self.assertIn("Tweaks and add-ons", ui.notice("feature_off", features=["tweaks"]))
        self.assertIn("&lt;b&gt;", ui.notice("feature_off", features=["zzz<b>"]))
        with self.assertRaises(ValueError):
            ui.refusal_alert("nope")


if __name__ == "__main__":
    unittest.main()


def group_ctx(hostile: str = "", deliver_private: bool = True) -> "ui.Ctx":
    ctx = max_ctx(hostile)
    ctx.in_group = True
    ctx.owner_name = (hostile or "Ann") * 30
    ctx.deliver_private = deliver_private
    ctx.bot_username = "ipa_test_bot"
    return ctx


PRIVATE_VERBS = ("p:b", "p:s", "ps", "ra", "lb", "lr", "lc", "pa", "pd", "px", "pr", "sv")


@unittest.skipUnless(HAVE_AIOGRAM, "aiogram is not installed")
class Groups(unittest.TestCase):
    def test_every_view_fits_in_a_group(self):
        for hostile in ("", EVIL, "&", "\U0001F600"):
            for dp in (True, False):
                ctx = group_ctx(hostile, dp)
                for name, text, kb in every_view(ctx):
                    with self.subTest(h=hostile, view=name):
                        self.assertLessEqual(ui.ulen(text), ui.MAX_TEXT)
                        check_html(self, text, name)
                        self.assertNotIn(FAKE_FILE_ID, text)
                        for d in callbacks(kb):
                            self.assertIsNotNone(ui.parse_cb(d), d)
                            self.assertFalse(any(d.endswith(":" + v) or (":" + v + ":") in d
                                                 for v in PRIVATE_VERBS), (name, d))

    def test_private_items_never_shown_in_a_group(self):
        ctx = group_ctx()
        marks = ["L" * 12, "P" * 12, "/t" + "x" * 17, "/p" + "y" * 17]
        priv = "\n".join(t for _n, t, _k in every_view(max_ctx()))
        for m in marks:
            self.assertIn(m, priv)   # the marks do show in private
        for name, text, kb in every_view(ctx):
            for m in marks:
                self.assertNotIn(m, text, name)
            for b in [b for row in (kb.inline_keyboard if kb else []) for b in row]:
                self.assertNotIn("LLLL", b.text, name)
                self.assertNotIn("PPPP", b.text, name)

    def test_owner_line(self):
        ctx = group_ctx(EVIL)
        text, _ = ui.render(ui.View("home"), ctx)
        self.assertTrue(text.startswith("👤 <b>"), text[:80])
        first = text.split("\n", 1)[0]
        self.assertIn("'s app", first)
        self.assertLessEqual(len(re.sub(r"&\w+;", "x", first)), 60)
        check_html(self, first)
        for name in ("queued", "running", "done", "failed", "cancelled", "files"):
            self.assertTrue(ui.render(ui.View(name), ctx)[0].startswith("👤 <b>"), name)
        # private chats, or no name: unchanged
        plain = max_ctx()
        self.assertEqual(ui.owner_line(plain), "")
        ctx = group_ctx()
        ctx.owner_name = " \u202e "
        self.assertEqual(ui.owner_line(ctx), "")
        priv = max_ctx()
        priv.owner_name = "Ann"
        self.assertEqual(ui.render(ui.View("home"), priv), ui.render(ui.View("home"), max_ctx()))

    def test_home_hides_private_only_buttons(self):
        ctx = group_ctx()
        ctx.features = None  # owners: every feature, still hidden in a group
        for view in ("home", "opts", "files", "done", "failed", "cancelled"):
            data = callbacks(ui.render(ui.View(view), ctx)[1])
            for v in PRIVATE_VERBS:
                self.assertNotIn(f"{TAG}:{v}", data, view)
            self.assertFalse(any(d.startswith(f"{TAG}:sv:") for d in data), view)
        for st in ({"state": "done", "size": 5, "warnings": [{"code": "arm64e"}]},
                   {"state": "failed", "reason": "timeout"}, {"state": "cancelled"}):
            ctx.status = st
            for view in ("home", "opts", "files", "done", "failed", "cancelled"):
                text = ui.render(ui.View(view), ctx)[0]
                for word in ("Patch again", "📚", "⭐", "💾", "/library"):
                    self.assertNotIn(word, text, (view, st["state"]))
        priv = max_ctx()
        self.assertIn(f"{TAG}:p:b", callbacks(ui.render(ui.View("home"), priv)[1]))
        self.assertIn(f"{TAG}:ra", callbacks(ui.render(ui.View("done"), priv)[1]))
        self.assertIsNone(ui.again_kb(TAG, None, in_group=True))
        self.assertIsNotNone(ui.again_kb(TAG, None))
        self.assertFalse(ui.can(group_ctx(), "library"))
        self.assertTrue(ui.can(group_ctx(), "tweaks"))
        self.assertTrue(ui.can(None, "library"))

    def test_private_views_refuse(self):
        ctx = group_ctx()
        for view in ("library", "presets", "preset_name", "again"):
            text, kb = ui.render(ui.View(view), ctx)
            self.assertIn("Open me in private", text, view)
            self.assertIn("https://t.me/ipa_test_bot?start=g", text, view)

    def test_delivery_copy(self):
        ctx = group_ctx(deliver_private=True)
        ctx.status = {"state": "done", "size": 5 * ui.MB, "started": 1.0, "finished": 5.0}
        done = ui.render(ui.View("done"), ctx)[0]
        self.assertIn("Sent to you in private", done)
        self.assertNotIn("right below", done)
        self.assertIn("in private", ui.render(ui.View("running"), ctx)[0])
        ctx.deliver_private = False
        self.assertIn("right below", ui.render(ui.View("done"), ctx)[0])
        self.assertIn("arrive here", ui.render(ui.View("running"), ctx)[0])
        check_html(self, ui.PRIVATE_FAILED_HTML)
        check_html(self, ui.SENT_PRIVATE_HTML)

    def test_prompt_asks_for_a_reply(self):
        for key in PROMPT_KEYS:
            self.assertIn("Reply to this message", ui.render(ui.View("prompt", prompt_key=key), group_ctx())[0])
            self.assertNotIn("Reply to this message", ui.render(ui.View("prompt", prompt_key=key), max_ctx())[0])

    def test_links_and_alerts(self):
        self.assertEqual(ui.private_link("@ipa_test_bot"), "https://t.me/ipa_test_bot?start=g")
        for bad in (None, "", "a", "x/y", "ipa bot", "ipa_test_bot?x=1", EVIL, "1abc", "a" * 33):
            self.assertIsNone(ui.private_link(bad), bad)
            self.assertIsNone(ui.private_kb(bad))
            check_html(self, ui.private_hint(bad))
        (btn,) = [b for row in ui.private_kb("ipa_test_bot").inline_keyboard for b in row]
        self.assertEqual(btn.url, "https://t.me/ipa_test_bot?start=g")
        for name in ("Ann", EVIL * 50, "", None, "\U0001F600" * 100):
            a = ui.owner_only_alert(name)
            self.assertLessEqual(len(a), 200)
            self.assertIn("belongs to", a)
            for ch in BIDI:
                self.assertNotIn(ch, a)
        self.assertIn("someone", ui.owner_only_alert(""))
        for a in (ui.PRIVATE_ONLY_ALERT, ui.SETUP_ELSEWHERE_ALERT):
            self.assertLessEqual(len(a), 200)
        for t in (ui.ANON_ADMIN_HTML, ui.SETUP_ELSEWHERE_HTML, ui.PRIVATE_ONLY_HTML, ui.cant_read_html(),
                  ui.notice("private_only", bot="ipa_test_bot"), ui.notice("private_only"),
                  ui.notice("setup_elsewhere")):
            check_html(self, t)
        self.assertIn("Remain anonymous", ui.ANON_ADMIN_HTML)
        self.assertIn("/setprivacy", ui.cant_read_html())

    def test_group_terms(self):
        text, kb = ui.group_terms(9999999999999999, EVIL * 40)
        check_html(self, text)
        (btn,) = [b for row in kb.inline_keyboard for b in row]
        self.assertEqual(btn.callback_data, "acc:ok:9999999999999999")
        self.assertIsNone(ui.parse_cb(btn.callback_data))
        self.assertEqual(ui.group_terms(0, "x")[1].inline_keyboard[0][0].callback_data, "acc:ok")

    def test_group_welcome(self):
        tier = {"upload": 1024 * ui.MB, "daily": 5, "staging": 1, "addons": 10}
        for kw in ({}, {"tier": tier, "jobs_today": 2}, {"features": frozenset()},
                   {"deliver_private": False, "bot_username": "ipa_test_bot", "maintenance": EVIL * 500}):
            text = ui.group_welcome({}, **kw)
            check_html(self, text)
            self.assertLessEqual(ui.ulen(text), 4096)
            self.assertIn("Only you can press", text)
        self.assertIn("sent to you in private", ui.group_welcome({}))
        self.assertIn("posted here", ui.group_welcome({}, deliver_private=False))
        self.assertIn("3 left today", ui.group_welcome({}, tier=tier, jobs_today=2))

    def test_group_welcome_reply_only(self):
        """Unless the bot sees every message (can_read True), files must be sent as replies:
        Telegram never delivers a plain file to a bot in privacy mode."""
        for can_read in (None, False):
            text = ui.group_welcome({}, can_read=can_read)
            check_html(self, text)
            self.assertIn("Reply to this message with your <code>.ipa</code>", text)
            self.assertIn("Reply to your panel with your tweaks", text)
            self.assertNotIn("Send an <code>.ipa</code> here", text)
            self.assertNotIn("tweaks here too", text)
            self.assertNotIn("Reply to your panel", ui.group_welcome({}, can_read=can_read, features=frozenset()))
        text = ui.group_welcome({}, can_read=True)
        self.assertIn("Send an <code>.ipa</code> here", text)
        self.assertIn("Send your tweaks here too", text)
        self.assertNotIn("Reply to this message", text)

    def test_group_panel_reply_only(self):
        def home(in_group, can_read, files):
            ctx = group_ctx() if in_group else max_ctx()
            ctx.features = None
            ctx.can_read = can_read
            ctx.status = {"state": "staging"}
            if not files:
                ctx.spec.update(files=[], cyan=[], icon=None, plist=None, entitlements=None)
            text = ui.render(ui.View("home"), ctx)[0]
            check_html(self, text)
            return text
        for can_read in (None, False):
            self.assertIn("reply to this panel with .deb", home(True, can_read, False))
            self.assertIn("Reply to this panel with tweaks any time", home(True, can_read, True))
        self.assertIn("send .deb, .dylib, .zip or .cyan files here", home(True, True, False))
        self.assertIn("Send tweaks any time", home(True, True, True))
        # private chats: never the reply wording, whatever can_read says
        for can_read in (None, False, True):
            self.assertIn("send .deb, .dylib, .zip or .cyan files here", home(False, can_read, False))
            self.assertNotIn("Reply to this panel", home(False, can_read, True))
