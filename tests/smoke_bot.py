"""Smoke test for bot/main.py with a fake Bot API session (no network).

Run: python tests/smoke_bot.py .   (needs aiogram==3.34.0)
"""
import asyncio
import io
import json
import os
import plistlib
import shutil
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")

from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.methods import (AnswerCallbackQuery, DeleteMessage, EditMessageReplyMarkup,  # noqa: E402
                             EditMessageText, GetFile, SendChatAction, SendDocument, SendMessage,
                             SetMessageReaction, SetMyCommands)
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter  # noqa: E402
from aiogram.types import File, Message, Update  # noqa: E402

from common import jobqueue as jq  # noqa: E402

TMP = tempfile.mkdtemp()
BOTAPI = os.path.join(TMP, "botapi")
JOBS = os.path.join(TMP, "jobs")
os.makedirs(os.path.join(BOTAPI, "tok", "documents"))
os.makedirs(JOBS)
os.environ.update(TELEGRAM_BOT_TOKEN="123:FAKE", ALLOWED_USER_IDS="111", BOT_API_DIR=BOTAPI,
                  JOBS_DIR=JOBS, MIN_FREE_DISK_GB="0", MAX_QUEUE="3")

from bot import ui  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.main import App  # noqa: E402

calls = []
paths = {}          # file_id -> path the fake GetFile returns
mid = [100]
fail_edits = [0]   # make the next n EditMessageText calls report the message gone
flood_edits = [0]  # make the next n EditMessageText calls raise a 1 s flood wait
refused = set()    # id() of calls that raised
# The refused request objects themselves, kept alive: once an object is freed, Python may give
# its id() to a new request, which would then be wrongly counted as refused (a real flake).
refused_keep = []


class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append(method)
        if isinstance(method, EditMessageText) and fail_edits[0] > 0:
            fail_edits[0] -= 1
            refused.add(id(method))
            refused_keep.append(method)
            raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
        if isinstance(method, EditMessageText) and flood_edits[0] > 0:
            flood_edits[0] -= 1
            refused.add(id(method))
            refused_keep.append(method)
            raise TelegramRetryAfter(method=method, message="Too Many Requests: retry after 1",
                                     retry_after=1)
        if isinstance(method, (SendMessage, SendDocument, EditMessageText)):
            mid[0] += 1
            m_id = method.message_id if isinstance(method, EditMessageText) else mid[0]
            return Message.model_validate({"message_id": m_id, "date": int(time.time()),
                                           "chat": {"id": 111, "type": "private"},
                                           "text": getattr(method, "text", "") or ""}).as_(bot)
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="u", file_path=paths.get(method.file_id))
        if isinstance(method, (SetMessageReaction, DeleteMessage, SendChatAction, SetMyCommands,
                               EditMessageReplyMarkup, AnswerCallbackQuery)):
            return True
        return True

    async def stream_content(self, *a, **k):
        if False:
            yield b""

    async def close(self):
        pass


def msg(uid, text=None, document=None, photo=None, n=[0], chat=None):
    n[0] += 1
    m = {"message_id": n[0], "date": int(time.time()), "chat": chat or {"id": uid, "type": "private"},
         "from": {"id": uid, "is_bot": False, "first_name": "u"}}
    if text is not None:
        m["text"] = text
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if document:
        m["document"] = document
    if photo:
        m["photo"] = [{"file_id": photo, "file_unique_id": photo, "width": 512, "height": 512,
                       "file_size": 1000}]
    return Update.model_validate({"update_id": n[0], "message": m})


def cb(uid, data, message_id=5, n=[1000], chat=None):
    n[0] += 1
    return Update.model_validate({"update_id": n[0], "callback_query": {
        "id": str(n[0]), "chat_instance": "c", "data": data,
        "from": {"id": uid, "is_bot": False, "first_name": "u"},
        "message": {"message_id": message_id, "date": int(time.time()),
                    "chat": chat or {"id": uid, "type": "private"}, "text": "x"}}})


GROUP = {"id": -100555, "type": "supergroup", "title": "g"}


def edits_ok():
    return [c for c in calls if isinstance(c, EditMessageText) and id(c) not in refused]


def last_panel_text():
    for c in reversed(calls):
        if isinstance(c, (SendMessage, EditMessageText)):
            return c.text or ""
    return ""


def doc(name, size=1000, file_id=None):
    return {"file_id": file_id or name, "file_unique_id": name, "file_name": name, "file_size": size}


def texts(of=None):
    of = calls if of is None else of
    return [getattr(c, "text", None) or "" for c in of if isinstance(c, (SendMessage, EditMessageText))]


def of_type(t):
    return [c for c in calls if isinstance(c, t)]


def cached(file_id, content=b"x"):
    p = os.path.join(BOTAPI, "tok", "documents", f"f_{len(paths)}_{os.path.basename(file_id)}")
    with open(p, "wb") as f:
        f.write(content)
    paths[file_id] = p
    return p


def btn(text):
    """callback_data of the first button containing text, in the newest panel with a keyboard."""
    for c in reversed(calls):
        if isinstance(c, (SendMessage, EditMessageText)) and c.reply_markup is not None:
            for row in c.reply_markup.inline_keyboard:
                for b in row:
                    if text in b.text:
                        return b.callback_data
            return None
    return None


def make_ipa(name="Demo"):
    buf = io.BytesIO()
    info = {"CFBundleDisplayName": name, "CFBundleIdentifier": "com.example.demo",
            "CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "45", "MinimumOSVersion": "14.0"}
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"Payload/{name}.app/Info.plist", plistlib.dumps(info))
        z.writestr(f"Payload/{name}.app/{name}", b"\0" * 16)
        z.writestr(f"Payload/{name}.app/PlugIns/W.appex/Info.plist", b"x")
    return buf.getvalue()


async def main():
    app = App(Config.from_env())
    app.bot.session = FakeSession()
    app.poll = 0.1
    app.min_edit = 0.0
    feed = lambda u: app.dp.feed_update(app.bot, u)  # noqa: E731
    ok = True

    def check(cond, what):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + what)
        ok &= bool(cond)

    async def wait_gone(path, tries=100):
        for _ in range(tries):
            if not os.path.exists(path):
                return True
            await asyncio.sleep(0.05)
        return False

    def staging():
        return [j for j in jq.all_jobs(JOBS) if j.state == jq.STAGING and j.spec.get("user_id") == 111]

    # ----- allow-list -----
    calls.clear()
    await feed(msg(999, "/start"))
    await feed(cb(999, "go"))
    await feed(cb(999, "a1b2c3:go"))
    check(calls == [], "stranger gets no reply to messages or buttons")

    await feed(msg(111, "/start", chat=GROUP))
    await feed(msg(111, document=doc("g.ipa"), chat=GROUP))
    check(calls == [], "an allowed user in a group chat gets no reply")

    await feed(msg(111, "/start"))
    check(any("private iOS app patcher" in t for t in texts()), "/start answers the owner")

    calls.clear()
    await app.set_commands()
    sc = of_type(SetMyCommands)
    check(len(sc) == 1 and sc[0].scope.chat_id == 111, "command menu set only for the allowed user")

    calls.clear()
    await feed(msg(111, document=doc("big.ipa", 5 * 1024**3)))
    check(any("Too big" in t for t in texts()), "oversized upload refused")

    # ----- (a) ipa -> one panel -----
    calls.clear()
    p = cached("ipa1", make_ipa())
    await feed(msg(111, document=doc("My App.ipa", file_id="ipa1")))
    jobs = staging()
    check(len(jobs) == 1 and jobs[0].spec["ipa"] == "app.ipa", "ipa creates a staging job")
    job = jobs[0]
    check(os.path.isfile(job.p("in", "app.ipa")) and not os.path.exists(p),
          "ipa moved out of the Bot API cache into the job")
    with_kb = [c for c in of_type(SendMessage) if c.reply_markup is not None]
    check(len(with_kb) == 1 and job.spec.get("panel") == mid[0],
          f"(a) one SendMessage with a keyboard, spec['panel'] is its id ({job.spec.get('panel')})")
    check((job.spec.get("info") or {}).get("bundle_id") == "com.example.demo"
          and (job.spec["info"].get("n_ext") == 1), "app card read from Info.plist")
    check(any("com.example.demo" in t for t in texts()), "panel shows the app card")
    panel = job.spec["panel"]

    calls.clear()
    await feed(msg(111, document=doc("notes.txt")))
    check(any("I can't use" in t for t in texts()), "unsupported type refused")
    check(of_type(SetMessageReaction), "refused upload gets a reaction")

    # ----- (b) a dylib -----
    calls.clear()
    cached("evil", b"dylib")
    await feed(msg(111, document=doc("../../evil name.dylib", file_id="evil")))
    job.reload()
    check(job.spec["files"] == ["evil_name.dylib"], "file name sanitised: %s" % job.spec["files"])
    check(of_type(SetMessageReaction) and any("Added" in c.text for c in of_type(SendMessage))
          and not any("Receiving" in t for t in texts()), "(b) reaction and re-posted panel with 'Added'")
    check(job.spec["panel"] != panel and of_type(DeleteMessage), "(b) panel bumped to the bottom")

    paths["xdeb"] = "/etc/passwd"
    calls.clear()
    await feed(msg(111, document=doc("x.deb", file_id="xdeb")))
    check(any("Couldn't receive" in t for t in texts()), "file path outside Bot API dir refused")

    # ----- (c) two uploads at once -----
    cached("a", b"a")
    cached("b", b"b")
    await asyncio.gather(feed(msg(111, document=doc("a.dylib", file_id="a"))),
                         feed(msg(111, document=doc("b.dylib", file_id="b"))))
    job.reload()
    check(sorted(job.spec["files"]) == ["a.dylib", "b.dylib", "evil_name.dylib"],
          f"(c) concurrent uploads both kept: {job.spec['files']}")

    # ----- (f) remove an add-on -----
    tag = ui.tag_of(job.id)
    panel = job.spec["panel"]
    await feed(cb(111, btn("Add-ons"), panel))
    i = job.spec["files"].index("a.dylib")
    wrong = "0000" if ui.h4("a.dylib") != "0000" else "1111"
    await feed(cb(111, f"{tag}:rm:{i}:{wrong}", panel))
    job.reload()
    check("a.dylib" in job.spec["files"] and os.path.isfile(job.p("in", "a.dylib")),
          "(f) wrong h4 removes nothing")
    await feed(cb(111, f"{tag}:rm:{i}:{ui.h4('a.dylib')}", panel))
    job.reload()
    check("a.dylib" not in job.spec["files"] and not os.path.exists(job.p("in", "a.dylib")),
          "(f) rm removes the file from in/ and the spec")

    # ----- (g) plist merge -----
    calls.clear()
    cached("pl", plistlib.dumps({"CFBundleURLTypes": [{"CFBundleURLSchemes": ["demo"]}], "X": 1}))
    await feed(msg(111, document=doc("extra.plist", file_id="pl")))
    job.reload()
    merged = job.p("in", "merge.plist")
    check(job.spec.get("plist") == "merge.plist" and os.path.isfile(merged)
          and plistlib.loads(open(merged, "rb").read())["X"] == 1, "(g) .plist stored as in/merge.plist")
    check(not [n for n in os.listdir(job.p("in")) if n.startswith(".upload-")], "(g) raw upload deleted")
    check(any("Added" in t and "Info.plist merge" in t for t in texts()), "(g) added notice for plist")
    calls.clear()
    cached("bad", json.dumps([1, 2]).encode())
    await feed(msg(111, document=doc("x.plist", file_id="bad")))
    check(any("won't work" in t for t in texts()), "(g) JSON array named x.plist rejected")
    check(not [n for n in os.listdir(job.p("in")) if n.startswith(".upload-")], "(g) rejected upload deleted")

    # ----- options -----
    panel = job.spec["panel"]
    await feed(cb(111, f"{tag}:p:h", panel))
    await feed(cb(111, btn("Options"), panel))
    data = btn("Fake-sign")
    check(data == f"{tag}:t:s:1", f"fake-sign button sets it on ({data})")
    await feed(cb(111, data, panel))
    await feed(cb(111, data, panel))
    job.reload()
    check(job.spec["options"].get("fakesign") is True, "(h) t:s:1 twice leaves fakesign on")

    await feed(cb(111, f"{tag}:p:h", panel))
    await feed(cb(111, btn("Name & icon"), panel))
    await feed(cb(111, btn("Name"), panel))
    calls.clear()
    await feed(msg(111, "-o /etc"))
    job.reload()
    check(any("won't work" in t for t in texts(of_type(EditMessageText))) and "name" not in job.spec["options"],
          "bad name rejected on the panel")
    await feed(msg(111, "Hello"))
    job.reload()
    check(job.spec["options"].get("name") == "Hello", "name saved")

    # ----- icon only after the Icon button -----
    calls.clear()
    cached("ph1", b"png")
    await feed(msg(111, photo="ph1"))
    job.reload()
    check(not job.spec.get("icon") and any("To change the icon" in t for t in texts())
          and not any("I can't use" in t for t in texts()),
          "a photo without the Icon prompt points to the Icon button")
    calls.clear()
    await feed(msg(111, document=doc("logo.PNG")))
    job.reload()
    check(not job.spec.get("icon") and any("To change the icon" in t for t in texts()),
          "a .png file without the Icon prompt points to the Icon button")
    await feed(cb(111, f"{tag}:u:k", job.spec["panel"]))
    cached("ph2", b"png")
    await feed(msg(111, photo="ph2"))
    job.reload()
    check(job.spec.get("icon") == "icon.png" and os.path.isfile(job.p("in", "icon.png")),
          "photo after the Icon prompt becomes the icon")

    # ----- an add-on arriving while a value prompt is armed keeps the prompt on screen -----
    await feed(cb(111, f"{tag}:v:n", job.spec["panel"]))
    calls.clear()
    cached("c1", b"c")
    await feed(msg(111, document=doc("c.dylib", file_id="c1")))
    job.reload()
    t = [c.text for c in of_type(SendMessage)]
    check("c.dylib" in job.spec["files"] and t and "New app name" in t[-1] and "Added" in t[-1],
          "add-on during the Name prompt re-posts the prompt with the Added notice")
    await feed(cb(111, f"{tag}:p:h", job.spec["panel"]))
    calls.clear()
    await feed(msg(111, "thanks"))
    job.reload()
    check(job.spec["options"].get("name") == "Hello", "text after leaving the prompt is not a new name")

    # ----- a rejected plist on its prompt shows the error under the title -----
    await feed(cb(111, f"{tag}:u:l", job.spec["panel"]))
    calls.clear()
    cached("bad2", json.dumps([1, 2]).encode())
    await feed(msg(111, document=doc("y.plist", file_id="bad2")))
    t = last_panel_text()
    check("New Info.plist merge" in t and "won't work" in t
          and t.index("New Info.plist merge") < t.index("won't work"),
          "rejected plist: error shown under the prompt title")
    await feed(cb(111, f"{tag}:p:h", job.spec["panel"]))

    # ----- plists whose canonical XML would be over 256 KB are refused at upload -----
    from common import plistcheck  # noqa: E402
    from worker import safety  # noqa: E402
    inner = list(range(40))
    fanout = plistlib.dumps({"k": [[inner] * 30] * 10}, fmt=plistlib.FMT_BINARY)
    blob = plistlib.dumps({"blob": b"\0" * 195000}, fmt=plistlib.FMT_BINARY)
    for label, data in (("data blob", blob), ("shared-reference fan-out", fanout)):
        check(len(data) <= plistcheck.MAX_PLIST_BYTES, f"{label} input is under the limit")
        tmpf = os.path.join(TMP, "canon.plist")
        with open(tmpf, "wb") as f:
            f.write(data)
        try:
            App.canonicalize(tmpf)
            refused = False
        except plistcheck.PlistError as e:
            refused = "256 KB" in str(e)
        check(refused, f"canonicalize refuses a {label} whose XML is over 256 KB")
        calls.clear()
        cached("big_" + label, data)
        await feed(msg(111, document=doc("big.plist", file_id="big_" + label)))
        job.reload()
        check(any("over 256 KB" in t for t in texts())
              and plistlib.loads(open(merged, "rb").read()).get("X") == 1,
              f"{label} plist refused at upload, merge.plist kept")
    # whatever canonicalize accepts, the worker's check accepts too
    ok_data = plistlib.dumps({"blob": b"\0" * 150000}, fmt=plistlib.FMT_BINARY)
    tmpf = os.path.join(TMP, "canon.plist")
    with open(tmpf, "wb") as f:
        f.write(ok_data)
    try:
        App.canonicalize(tmpf)
        safety.check_plist(tmpf)
        passed = True
    except Exception as e:
        print("   ", type(e).__name__, e)
        passed = False
    check(passed, "canonical output near the limit passes worker safety.check_plist")

    # ----- a panel that is gone is re-sent -----
    old = job.spec["panel"]
    calls.clear()
    fail_edits[0] = 1
    await feed(cb(111, f"{tag}:p:a", old))
    job.reload()
    check(of_type(SendMessage) and job.spec["panel"] == mid[0] and job.spec["panel"] != old,
          "gone panel: a new one is sent and its id stored")
    panel = job.spec["panel"]

    # ----- (k) queue full -----
    others = []
    for uid in (222, 333, 444):
        j = jq.create(JOBS, uid, uid)
        j.set_status(jq.QUEUED)
        others.append(j)
    calls.clear()
    await feed(cb(111, f"{tag}:go", panel))
    ans = of_type(AnswerCallbackQuery)
    job.reload()
    check(len(ans) == 1 and ans[0].show_alert and job.state == jq.STAGING, "(k) queue full alert, job kept")
    for j in others:
        j.delete()

    # ----- (e) go twice -----
    calls.clear()
    await feed(cb(111, f"{tag}:go", panel))
    await feed(cb(111, f"{tag}:go", panel))
    job.reload()
    ans = of_type(AnswerCallbackQuery)
    queued = [j for j in jq.all_jobs(JOBS) if j.state == jq.QUEUED]
    check(len(queued) == 1 and job.state == jq.QUEUED, "(e) one queued job")
    check(len(ans) == 2 and "Already queued" in (ans[1].text or ""), "(e) second press says Already queued")
    check(job.spec["options"] == {"fakesign": True, "name": "Hello"},
          f"job queued with options {job.spec['options']}")
    # the only job in the queue is position 1: 'Next up' (later positions read 'Queued')
    check(any("Next up" in t for t in texts()), "panel shows Next up")

    calls.clear()
    await feed(msg(111, document=doc("Other.ipa")))
    check(any("already have a job" in t for t in texts()), "one job per user")

    # ----- (i) done -----
    panel = job.spec["panel"]
    calls.clear()
    with open(job.p("out", "patched.ipa"), "wb") as f:
        f.write(b"patched")
    t0 = time.time()
    job.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=t0 - 65, finished=t0,
                   reason="ok")
    check(await wait_gone(job.path), "job folder deleted after sending")
    sent = of_type(SendDocument)
    check(len(sent) == 1 and sent[0].document.filename == "Hello-patched.ipa",
          "result sent back as Hello-patched.ipa (the new display name)")
    check(sent and ui.ulen(sent[0].caption or "") <= 1024 and "Hello" in (sent[0].caption or ""),
          "caption within 1024")
    check(sent and sent[0].reply_parameters is not None and sent[0].reply_parameters.message_id == panel,
          "(i) document replies to the panel")
    check(any(c.message_id == panel and "Done" in c.text for c in of_type(EditMessageText)),
          "(i) panel edited to Done")

    # ----- (j) failed -----
    j2 = jq.create(JOBS, 111, 111)
    log_lines = ["x" * 300] * 19 + ["[!] <boom> encrypted"]
    j2.set_status(jq.FAILED, error="the patching tool failed", log=log_lines, reason="encrypted",
                  started=time.time() - 5, finished=time.time())
    calls.clear()
    app.track(j2.id)
    check(await wait_gone(j2.path), "failed job deleted")
    fails = [t for t in texts() if "Patching failed" in t]
    check(fails and "&lt;boom&gt;" in fails[-1], "(j) error shows escaped log tail")
    check(fails and "main binary is encrypted" in fails[-1], "(j) encryption hint")
    check(fails and ui.ulen(fails[-1]) <= 4096, "(j) failure text within 4096")

    # ----- (d) stale tag -----
    cached("ipaA", make_ipa("A"))
    await feed(msg(111, document=doc("A.ipa", file_id="ipaA")))
    ja = staging()[0]
    await feed(cb(111, f"{ui.tag_of(ja.id)}:x", ja.spec["panel"]))
    await feed(cb(111, f"{ui.tag_of(ja.id)}:x!", ja.spec["panel"]))
    check(not os.path.exists(ja.path), "discard deletes the job")
    cached("ipaB", make_ipa("B"))
    await feed(msg(111, document=doc("B.ipa", file_id="ipaB")))
    jb = staging()[0]
    calls.clear()
    await feed(cb(111, f"{ui.tag_of(ja.id)}:go", 5))
    ans = of_type(AnswerCallbackQuery)
    jb.reload()
    check(len(ans) == 1 and ans[0].show_alert and jb.state == jq.STAGING, "(d) stale tag gets the alert")
    check(of_type(EditMessageReplyMarkup), "(d) stale keyboard stripped")
    calls.clear()
    await feed(cb(111, f"{ui.tag_of(ja.id)}:go", 77, chat=GROUP))
    check(not of_type(EditMessageReplyMarkup), "a button in a group never strips someone's keyboard")

    # ----- (l) stranger presses a live button -----
    calls.clear()
    await feed(cb(999, f"{ui.tag_of(jb.id)}:go", jb.spec["panel"]))
    jb.reload()
    check(calls == [] and jb.state == jq.STAGING, "(l) stranger pressing a panel button gets no calls")

    # ----- /status and /cancel -----
    calls.clear()
    await feed(msg(111, "/status"))
    jb.reload()
    check(of_type(SendMessage) and jb.spec["panel"] == mid[0], "/status re-posts the panel")
    calls.clear()
    await feed(msg(111, "/cancel"))
    check(not os.path.exists(jb.path) and any("Cancelled" in t for t in texts()), "/cancel discards")
    calls.clear()
    await feed(msg(111, "/cancel"))
    check(any("Nothing to cancel" in t for t in texts()), "nothing to cancel")
    calls.clear()
    await feed(msg(111, "/status"))
    check(any("Nothing in progress" in t for t in texts()), "/status with no job")

    # ----- cancel a queued job from the panel -----
    cached("ipaC", make_ipa("C"))
    await feed(msg(111, document=doc("C.ipa", file_id="ipaC")))
    jc = staging()[0]
    tc, pc = ui.tag_of(jc.id), jc.spec["panel"]
    await feed(cb(111, f"{tc}:go", pc))
    jc.reload()
    check(jc.state == jq.QUEUED, "job C queued")
    calls.clear()
    await feed(cb(111, f"{tc}:k", pc))
    check(any("Stop this job?" in t for t in texts()), "Cancel job asks to confirm")
    await feed(cb(111, f"{tc}:k!", pc))
    check(await wait_gone(jc.path), "k! on a queued job deletes it")
    check(any("Cancelled" in t for t in texts()), "panel shows Cancelled")

    # ----- the panel of a RUNNING job is stored in job.json -----
    jr = jq.create(JOBS, 111, 111)
    jr.set_status(jq.RUNNING, started=time.time())
    app.store_panel(jr, 4242)
    check(jq.load(JOBS, jr.id).spec.get("panel") == 4242, "a RUNNING job's new panel id survives a restart")
    for data in (f"{ui.tag_of(jr.id)}:go", f"{ui.tag_of(jr.id)}:t:s:1"):
        calls.clear()
        await feed(cb(111, data, 4242))
        ans = of_type(AnswerCallbackQuery)
        check(len(ans) == 1 and ans[0].text == ui.ALREADY_RUNNING_TOAST,
              "a staging button on a RUNNING job gets the already-patching toast")
    jr.reload()
    check(not jr.spec.get("options"), "the RUNNING job's options are unchanged")
    jr.delete()
    app.panels.pop(jr.id, None)

    # ----- while the .ipa downloads, the panel stays on Receiving -----
    jw = jq.create(JOBS, 111, 111)
    jw.spec.update(ipa_name="Huge.ipa", ipa_size=1024 * 1024 * 1024)
    jw.save_spec()
    app.session(111).job_id, app.session(111).view = jw.id, "home"
    calls.clear()
    cached("w1", b"w")
    await feed(msg(111, document=doc("w.dylib", file_id="w1")))
    sm = of_type(SendMessage)
    check(sm and "Receiving" in sm[-1].text and "Added" in sm[-1].text and sm[-1].reply_markup is None
          and "Couldn't read" not in sm[-1].text, "add-on during the download keeps Receiving, no keyboard")
    calls.clear()
    await feed(msg(111, "/status"))
    sm = of_type(SendMessage)
    check(sm and "Receiving" in sm[-1].text and sm[-1].reply_markup is None, "/status during the download")
    await feed(msg(111, "/cancel"))
    check(not os.path.exists(jw.path), "download job discarded")

    # ----- a Unicode (Arabic) .ipa name is shown as is; the file on disk stays app.ipa -----
    arabic = "\u062a\u0637\u0628\u064a\u0642 \u0631\u0627\u0626\u0639.ipa"
    calls.clear()
    cached("ipaAR", make_ipa("AR"))
    await feed(msg(111, document=doc(arabic, file_id="ipaAR")))
    jar = staging()
    check(len(jar) == 1 and jar[0].spec.get("ipa_name") == arabic and jar[0].spec.get("ipa") == "app.ipa"
          and os.path.isfile(jar[0].p("in", "app.ipa")), "Arabic ipa name kept in the spec, file is in/app.ipa")
    check(any(arabic in t for t in texts()), "Arabic ipa name shown in the panel")
    wire = App.wire_name(jar[0].spec) if jar else ""
    check(wire.startswith("\u062a\u0637\u0628\u064a\u0642") and wire.endswith("-patched.ipa")
          and "/" not in wire, "result name keeps the Arabic letters")
    check(App.wire_name({"ipa_name": "a.ipa", "info": {"bundle_id": "com.x.Demo"},
                         "options": {}}) == "a-patched.ipa", "ASCII result name unchanged")
    await feed(msg(111, "/cancel"))
    check(not staging(), "Arabic-named job discarded")

    # ----- an HTML-looking .ipa name is escaped everywhere it is shown -----
    calls.clear()
    cached("ipaH", b"not a zip")  # app card unreadable: the home panel shows the file name
    await feed(msg(111, document=doc("A<b>&B.ipa", file_id="ipaH")))
    jh = staging()
    shown = texts()
    check(len(jh) == 1 and jh[0].spec.get("ipa_name") == "A<b>&B.ipa", "HTML-looking ipa name kept as typed")
    check(any("A&lt;b&gt;&amp;B" in t for t in shown) and not any("A<b>&B" in t for t in shown),
          "HTML-looking ipa name escaped in the panel")
    cap = ui.caption(app.ctx(jh[0])) if jh else ""
    check("A<b>" not in cap, "HTML-looking ipa name not raw in the caption")
    await feed(msg(111, "/cancel"))

    # ----- the multipart file name falls back to ASCII if a name could break the header -----
    real_out_name = ui.out_name
    for bad in ('x"y-patched.ipa', "x\ny-patched.ipa", "a/b-patched.ipa"):
        ui.out_name = lambda spec, bad=bad: bad
        try:
            got = App.wire_name({"info": {"bundle_id": "com.example.Demo"}})
        finally:
            ui.out_name = real_out_name
        check(got == "Demo-patched.ipa", f"unsafe header name falls back to the bundle id ({ascii(bad)})")

    # ----- a flood wait does not lose the final view, and never blocks the user lock -----
    jf = jq.create(JOBS, 111, 111)
    jf.spec["panel"] = 9001
    jf.save_spec()
    jf.set_status(jq.FAILED, error="boom", log=[], reason="failed", started=time.time() - 5,
                  finished=time.time())
    calls.clear()
    flood_edits[0] = 6  # more failed polls than the old 5-try limit allowed
    app.track(jf.id)
    await asyncio.sleep(0.3)
    t0 = time.monotonic()
    async with app.lock(111):
        waited = time.monotonic() - t0
    check(waited < 0.2, f"user lock free during the flood wait ({waited:.2f}s)")
    check(await wait_gone(jf.path, tries=300), "failed job deleted after the flood wait")
    check(flood_edits[0] == 0 and any("Patching failed" in c.text for c in edits_ok()),
          "failed view shown once the flood wait ended")

    # ----- delivery: a failed 'done' edit is retried -----
    jd = jq.create(JOBS, 111, 111)
    jd.spec["panel"] = 9100
    jd.save_spec()
    with open(jd.p("out", "patched.ipa"), "wb") as f:
        f.write(b"patched")
    calls.clear()
    jd.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                  finished=time.time(), reason="ok")
    flood_edits[0] = 2  # the 'uploading' edit and the first 'done' edit hit a flood wait
    app.track(jd.id)
    check(await wait_gone(jd.path, tries=200), "delivered job deleted")
    check(of_type(SendDocument) and any("Done" in c.text for c in edits_ok()),
          "Done shown on the panel after a failed edit")

    # ----- fetch's move reports what really happened: rename, or a copy after EXDEV -----
    import errno
    mv = os.path.join(TMP, "mv")
    os.makedirs(mv, exist_ok=True)
    for n in ("a", "b"):
        with open(os.path.join(mv, n), "wb") as f:
            f.write(b"data")
    how = App.move_file(os.path.join(mv, "a"), os.path.join(mv, "a2"))
    check(how == "rename" and os.path.isfile(os.path.join(mv, "a2")), "move on one mount is a rename")
    real_rename = os.rename

    def cross_mount(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    os.rename = cross_mount
    try:
        how = App.move_file(os.path.join(mv, "b"), os.path.join(mv, "b2"))
    finally:
        os.rename = real_rename
    check(how == "copy" and os.path.isfile(os.path.join(mv, "b2"))
          and not os.path.exists(os.path.join(mv, "b")), "EXDEV falls back to a copy, logged as copy")

    # ----- the janitor never removes a job the bot is still tracking (delivering) -----
    old_end = time.time() - app.cfg.job_ttl - 120  # finished longer ago than the TTL
    ages = []
    for _ in range(2):
        j = jq.create(JOBS, 111, 111)
        j.set_status(jq.DONE, result="out/patched.ipa", size=1, log=[], started=old_end - 5,
                     finished=old_end, reason="ok")
        ages.append(j)
    kept_job, swept_job = ages
    app.tracked.add(kept_job.id)  # as track() does; no tracker task, so nothing delivers it
    try:
        jan = asyncio.create_task(app.janitor_loop())  # the real loop: sweeps at once, then sleeps
        await wait_gone(swept_job.path, tries=100)
        jan.cancel()
        try:
            await jan
        except asyncio.CancelledError:
            pass
    finally:
        app.tracked.discard(kept_job.id)
    check(not os.path.exists(swept_job.path), "janitor removes an old untracked finished job")
    check(os.path.isdir(kept_job.path), "janitor keeps an equally old job the bot is tracking")
    kept_job.delete()

    print("ALL PASS" if ok else "SOME FAILED")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if ok else 1)


asyncio.run(main())
