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
                             EditMessageText, ExportChatInviteLink, GetChat, GetChatMember, GetFile, GetMe,
                             SendChatAction, SendDocument, SendMessage, SetMessageReaction, SetMyCommands)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter  # noqa: E402
from aiogram.types import BotFullInfo, ChatFullInfo, File, Message, Update  # noqa: E402

from common import jobqueue as jq  # noqa: E402

TMP = tempfile.mkdtemp()
BOTAPI = os.path.join(TMP, "botapi")
JOBS = os.path.join(TMP, "jobs")
os.makedirs(os.path.join(BOTAPI, "tok", "documents"))
STATE = os.path.join(TMP, "state")
os.makedirs(JOBS)
os.environ.update(TELEGRAM_BOT_TOKEN="123:FAKE", ALLOWED_USER_IDS="111", BOT_API_DIR=BOTAPI,
                  JOBS_DIR=JOBS, STATE_DIR=STATE, MIN_FREE_DISK_GB="0", MAX_QUEUE="3")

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
gates = {}         # file_id -> asyncio.Event: the fake GetFile waits for it (a slow download)
send_delay = [0.0]  # seconds the fake SendDocument takes (a slow upload)
edit_log = []      # (time.monotonic(), EditMessageText) for every edit attempt, to check edit spacing
sent_ids = {}      # id(SendMessage) -> the message id the fake API gave it (calls keeps them alive)
bad_files = set()  # file ids the fake GetFile refuses with a Telegram error (a file gone from Telegram)
fail_send = [0]    # make the next n SendDocument calls fail (a file too big for Telegram)
BOT_USERNAME = "ipa_test_bot"
BOT_ID = 123
# The fake channel world: chats[chat_id] = dict for getChat (or an Exception to raise);
# members[(chat_id, user_id)] = a status string ('member', 'left', 'kicked', 'creator',
# 'administrator', 'restricted', 'restricted_out') or an Exception to raise.
chats = {}
members = {}
invite_links = {}  # chat id -> the link exportChatInviteLink returns (missing: it fails)
send_fail = {}     # chat id -> an Exception SendMessage raises for it (a blocked user, a flood wait)
send_times = []    # (time.monotonic(), SendMessage) for every message sent (keeps the objects alive)
# Groups: group_clock[0], when set, is the App's limiter clock; every call that writes into a group
# (negative chat id) is logged with it: (clock, method). doc_forbidden: user ids whose private chat
# refuses SendDocument (they never started the bot). me_flags: extra getMe fields.
group_clock = [None]
group_log = []
doc_forbidden = set()
me_flags = {}


def chat_member(chat_id, user_id):
    st = members.get((chat_id, user_id), "left")
    if isinstance(st, Exception):
        raise st
    user = {"id": user_id, "is_bot": user_id == BOT_ID, "first_name": "m"}
    from aiogram.types import (ChatMemberAdministrator, ChatMemberBanned, ChatMemberLeft, ChatMemberMember,
                               ChatMemberOwner, ChatMemberRestricted)
    if st == "member":
        return ChatMemberMember(user=user)
    if st == "creator":
        return ChatMemberOwner(user=user, is_anonymous=False)
    if st == "kicked":
        return ChatMemberBanned(user=user, until_date=0)
    if st == "administrator":
        flags = {k: True for k, f in ChatMemberAdministrator.model_fields.items()
                 if f.is_required() and f.annotation is bool}
        return ChatMemberAdministrator(**{**flags, "user": user})
    if st in ("restricted", "restricted_out"):
        flags = {k: False for k, f in ChatMemberRestricted.model_fields.items()
                 if f.is_required() and f.annotation is bool}
        return ChatMemberRestricted(**{**flags, "user": user, "is_member": st == "restricted",
                                       "until_date": 0})
    return ChatMemberLeft(user=user)


class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append(method)
        cid_ = getattr(method, "chat_id", None)
        if group_clock[0] is not None and isinstance(cid_, int) and cid_ < 0:
            group_log.append((group_clock[0](), method))
        if isinstance(method, SendDocument) and method.chat_id in doc_forbidden:
            refused.add(id(method))
            refused_keep.append(method)
            raise TelegramForbiddenError(method=method, message="Forbidden: bot can't initiate conversation with a user")
        if isinstance(method, SendMessage):
            send_times.append((time.monotonic(), method))
        if isinstance(method, EditMessageText):
            edit_log.append((time.monotonic(), method))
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
        if isinstance(method, SendDocument) and send_delay[0] > 0:
            await asyncio.sleep(send_delay[0])
        if isinstance(method, SendDocument) and fail_send[0] > 0:
            fail_send[0] -= 1
            refused.add(id(method))
            refused_keep.append(method)
            raise TelegramBadRequest(method=method, message="Bad Request: file is too big")
        if isinstance(method, GetFile) and method.file_id in bad_files:
            refused.add(id(method))
            refused_keep.append(method)
            raise TelegramBadRequest(method=method, message="Bad Request: wrong file identifier")
        if isinstance(method, SendMessage) and method.chat_id in send_fail:
            refused.add(id(method))
            refused_keep.append(method)
            exc = send_fail[method.chat_id]
            raise exc(method) if callable(exc) else exc
        if isinstance(method, GetChatMember):
            return chat_member(method.chat_id, method.user_id)
        if isinstance(method, GetChat):
            c = chats.get(method.chat_id)
            if c is None and isinstance(method.chat_id, str):
                c = next((v for v in chats.values() if isinstance(v, dict)
                          and "@" + str(v.get("username")) == method.chat_id), None)
            if c is None or isinstance(c, Exception):
                raise c or TelegramBadRequest(method=method, message="Bad Request: chat not found")
            flags = {k: 0 for k, f in ChatFullInfo.model_fields.items() if f.is_required()
                     and f.annotation is int}
            return ChatFullInfo(**{**flags, "accepted_gift_types": {
                "unlimited_gifts": False, "limited_gifts": False, "unique_gifts": False,
                "premium_subscription": False, "gifts_from_channels": False}, **c})
        if isinstance(method, ExportChatInviteLink):
            link = invite_links.get(method.chat_id)
            if link is None:
                raise TelegramBadRequest(method=method, message="Bad Request: not enough rights")
            return link
        if isinstance(method, (SendMessage, SendDocument, EditMessageText)):
            mid[0] += 1
            m_id = method.message_id if isinstance(method, EditMessageText) else mid[0]
            sent_ids[id(method)] = m_id
            cid = method.chat_id if isinstance(method.chat_id, int) else 111
            return Message.model_validate({"message_id": m_id, "date": int(time.time()),
                                           "chat": {"id": cid, "type": "supergroup" if cid < 0 else "private"},
                                           "text": getattr(method, "text", "") or ""}).as_(bot)
        if isinstance(method, GetMe):
            flags = {k: False for k, f in BotFullInfo.model_fields.items() if f.is_required()
                     and f.annotation is bool}
            return BotFullInfo(**{**flags, "id": BOT_ID, "is_bot": True, "first_name": "b",
                                  "username": BOT_USERNAME, **me_flags})
        if isinstance(method, GetFile):
            if method.file_id in gates:
                await gates[method.file_id].wait()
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


def msg(uid, text=None, document=None, photo=None, n=[0], chat=None, reply_doc=None, first="u",
        username=None, forward=None):
    n[0] += 1
    sender = {"id": uid, "is_bot": False, "first_name": first}
    if username:
        sender["username"] = username
    m = {"message_id": n[0], "date": int(time.time()), "chat": chat or {"id": uid, "type": "private"},
         "from": sender}
    if forward is not None:  # a forward_origin dict (a channel post, a user, a hidden user)
        m["forward_origin"] = forward
    if reply_doc is not None:  # this message replies to an earlier one that holds reply_doc
        m["reply_to_message"] = {"message_id": max(1, n[0] - 1), "date": int(time.time()),
                                 "chat": chat or {"id": uid, "type": "private"},
                                 "from": {"id": uid, "is_bot": False, "first_name": "u"},
                                 "document": reply_doc}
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


def cb(uid, data, message_id=5, n=[1000], chat=None, first="u"):
    n[0] += 1
    return Update.model_validate({"update_id": n[0], "callback_query": {
        "id": str(n[0]), "chat_instance": "c", "data": data,
        "from": {"id": uid, "is_bot": False, "first_name": first},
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


def make_ipa(name="Demo", bundle="com.example.demo", extra=()):
    buf = io.BytesIO()
    info = {"CFBundleDisplayName": name, "CFBundleIdentifier": bundle,
            "CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "45", "MinimumOSVersion": "14.0"}
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"Payload/{name}.app/Info.plist", plistlib.dumps(info))
        z.writestr(f"Payload/{name}.app/{name}", b"\0" * 16)
        z.writestr(f"Payload/{name}.app/PlugIns/W.appex/Info.plist", b"x")
        for member in extra:  # paths inside the .app (an already-patched app)
            z.writestr(f"Payload/{name}.app/{member}", b"x")
    return buf.getvalue()


async def main():
    app = App(Config.from_env())
    app.bot.session = FakeSession()
    feed = lambda u: app.dp.feed_update(app.bot, u)  # noqa: E731
    ok = True

    def check(cond, what):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + what)
        ok &= bool(cond)

    check(app.min_edit == 3.0 and app.dl_poll == 2.0 and app.up_tick == 5.0,
          "progress timing defaults (3 s edits, 2 s download polls, 5 s upload ticks)")
    app.poll = 0.1
    app.min_edit = 0.0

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
    check(sc and "library" in [c.command for c in sc[0].commands], "the command menu has /library")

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
    check(job.spec["options"] == {"fakesign": True, "thin": True, "name": "Hello"},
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

    await progress_checks(app, feed, check, wait_gone, staging)
    await shortcut_checks(app, feed, check, wait_gone, staging)
    await small_batch_checks(app, feed, check, wait_gone, staging)
    await command_checks(app, feed, check, wait_gone, staging)
    await preset_checks(app, feed, check, wait_gone, staging)
    await access_checks(check)
    await group_checks(check)

    print("ALL PASS" if ok else "SOME FAILED")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if ok else 1)


async def wait_for(cond, tries=100, step=0.05):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(step)
    return False


async def progress_checks(app, feed, check, wait_gone, staging):
    MB = 1024 * 1024
    # The Bot API server keeps files it is still downloading in <BOT_API_DIR>/<token>/temp/.
    # A ':' cannot be in a Windows file name, so the test points the bot at a 'tok' folder.
    check(app.dl_dir == os.path.join(app.cfg.bot_api_dir, app.cfg.token, "temp"),
          "download progress reads the token folder's temp dir")
    app.dl_dir = os.path.join(BOTAPI, "tok", "temp")
    os.makedirs(app.dl_dir, exist_ok=True)
    app.dl_poll = 0.05

    # ----- scan_download lists the partial files -----
    scan = os.path.join(TMP, "scan")
    os.makedirs(scan)
    now = time.time()
    for name, size, age in (("recent", 40, 0), ("bigger", 150, 0), ("old", 60, 120)):
        fp = os.path.join(scan, name)
        with open(fp, "wb") as f:
            f.write(b"\1" * size)
        os.utime(fp, (now - age, now - age))
    os.makedirs(os.path.join(scan, "adir"))

    def by_name(found):
        return {k[0]: v for k, v in found.items()}
    check(by_name(App.scan_download(scan, now)) == {"recent": (40, 40), "bigger": (150, 150)},
          "scan: recent regular files only, with received bytes and size")
    check(sorted(by_name(App.scan_download(scan))) == ["bigger", "old", "recent"],
          "scan without a time (the snapshot): every regular file")
    if hasattr(os.stat(scan), "st_blocks"):  # POSIX: sparse files and symlinks
        sp = os.path.join(scan, "sparse")
        with open(sp, "wb") as f:
            f.seek(4 * MB)
            f.write(b"\1")
        got = by_name(App.scan_download(scan, time.time())).get("sparse")
        check(got is not None and got[0] < MB and got[1] > 4 * MB,
              f"scan: a sparse file counts its allocated blocks ({got})")
        outside = os.path.join(TMP, "outside")
        with open(outside, "wb") as f:
            f.write(b"\1" * 90)
        os.symlink(outside, os.path.join(scan, "link"))
        check("link" not in by_name(App.scan_download(scan, time.time())), "scan: symlinks are not followed")
    shutil.rmtree(scan, ignore_errors=True)

    # ----- pick_download: which partial file is this job's -----
    A, B, C, D = ("a", 1), ("b", 2), ("c", 3), ("d", 4)
    app.dl_claims.clear()
    pick = app.pick_download
    check(pick("j1", {A: (40, 40), C: (10, 10)}, 100, frozenset({A})) == (C, 10) and app.dl_claims == {"j1": C},
          "pick: a file that existed before the download is not this job's")
    app.dl_claims.clear()
    check(pick("j1", {A: (40, 40), B: (150, 150)}, 100, frozenset()) == (A, 40),
          "pick: a file over the total is not this job's")
    app.dl_claims.clear()
    check(pick("j1", {A: (40, 40), C: (10, 10)}, 100, frozenset()) is None and not app.dl_claims,
          "pick: two new files: no percentage (an add-on or another download could be either)")
    app.dl_claims["j1"] = C
    check(pick("j2", {A: (40, 40), C: (10, 10)}, 100, frozenset()) == (A, 40),
          "pick: a file another job follows is not this job's")
    check(pick("j1", {A: (40, 40), C: (12, 12), D: (90, 90)}, 100, frozenset()) == (C, 12),
          "pick: a job keeps following its file when other files appear")
    del app.dl_claims["j2"]
    check(pick("j1", {A: (41, 41)}, 100, frozenset()) == (A, 41) and app.dl_claims == {"j1": A},
          "pick: when its file is gone, a single new file is claimed")
    app.dl_claims.clear()
    check(pick("j1", {("a", 9): (5, 5)}, 100, frozenset({A})) == (("a", 9), 5),
          "pick: a new file that reuses an old name is a new file")
    app.dl_claims.clear()

    # ----- the .ipa download shows a percentage before the file arrives -----
    total = 10 * MB
    gates["slow"] = asyncio.Event()
    stale = os.path.join(app.dl_dir, "stale")  # another download, already in flight: 50%/60% if picked
    with open(stale, "wb") as f:
        f.write(b"\1" * (5 * MB))
    calls.clear()
    task = asyncio.create_task(feed(msg(111, document=doc("Slow.ipa", size=total, file_id="slow"))))
    check(await wait_for(lambda: any(isinstance(c, GetFile) and c.file_id == "slow" for c in calls)),
          "the .ipa download is in flight")
    with open(stale, "ab") as f:
        f.write(b"\1" * MB)
    part = os.path.join(app.dl_dir, "part1")
    with open(part, "wb") as f:
        f.write(b"\1" * (3 * MB))
    shown = await wait_for(lambda: any("30%" in t and " of " in t and "MB" in t for t in texts()))
    check(shown, "receiving panel shows 30% and 'of ... MB' while downloading")
    check(not any("50%" in t or "60%" in t for t in texts()),
          "a temp file that was there before the download started is not shown")
    with open(part, "ab") as f:
        f.write(b"\1" * (3 * MB))
    shown = await wait_for(lambda: any("60%" in t for t in texts()))
    check(shown, "receiving panel moves to 60%")
    with_pct = [t for t in texts(of_type(EditMessageText)) if "%" in t]
    check(len(with_pct) <= 3, f"download progress edits only when the percent changes ({len(with_pct)})")

    # the download watcher edits at most every min_edit s, even when the percent rises every poll
    app.min_edit = 0.5
    t1 = time.monotonic()
    for _ in range(15):  # 60% -> 90%, 2% every 0.1 s
        with open(part, "ab") as f:
            f.write(b"\1" * (total // 50))
        await asyncio.sleep(0.1)
    await asyncio.sleep(app.min_edit + 0.3)
    span = time.monotonic() - t1
    stamps = [t for t, c in edit_log if t >= t1 and id(c) not in refused and "%" in (c.text or "")]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    check(len(stamps) >= 2 and all(g >= app.min_edit - 0.05 for g in gaps)
          and len(stamps) <= span / app.min_edit + 1,
          f"download progress edits are spaced by min_edit ({len(stamps)} edits in {span:.1f}s, "
          f"min gap {min(gaps, default=0):.2f}s)")
    app.min_edit = 0.0

    # a notice on the Receiving panel stays readable: the watcher leaves it alone for notice_keep s
    app.notice_keep = 0.6
    t2 = time.monotonic()
    await feed(msg(111, photo="pic"))
    notes = [t for t, c in edit_log if t >= t2 and id(c) not in refused and "Name &amp; icon" in (c.text or "")]
    with open(part, "ab") as f:
        f.write(b"\1" * (total * 95 // 100 - os.path.getsize(part)))  # -> 95%
    shown = await wait_for(lambda: any("95%" in t for t in texts()))
    after = [t for t, c in edit_log if t >= t2 and id(c) not in refused and "95%" in (c.text or "")]
    check(len(notes) == 1 and shown and after and after[0] - notes[0] >= app.notice_keep - 0.05,
          f"a notice on the Receiving panel is not overwritten by the download percentage right away")
    app.notice_keep = 8.0

    # ----- an add-on sent while the .ipa is still downloading gets no watcher -----
    fetched = []
    real_fetch = app.fetch

    async def spy_fetch(file_id, dest, watch=None):
        fetched.append((file_id, watch))
        return await real_fetch(file_id, dest, watch)
    app.fetch = spy_fetch
    gates["slowdeb"] = asyncio.Event()
    calls.clear()
    deb_task = asyncio.create_task(feed(msg(111, document=doc("t.deb", size=4 * MB, file_id="slowdeb"))))
    check(await wait_for(lambda: any(isinstance(c, GetFile) and c.file_id == "slowdeb" for c in calls)),
          "the add-on download is in flight while the .ipa still downloads")
    part2 = os.path.join(app.dl_dir, "part2")
    with open(part2, "wb") as f:
        f.write(b"\1" * (3 * MB))  # 75% of the .deb, 30% of the .ipa
    await asyncio.sleep(0.4)
    check([w for f, w in fetched if f == "slowdeb"] == [None], "an add-on download starts no progress watcher")
    check(not any("75%" in t or "30%" in t for t in texts()),
          "an add-on download's file never shows as a percentage")
    os.remove(part2)
    cached("slowdeb", b"deb")
    gates["slowdeb"].set()
    await deb_task
    check(not any(BOTAPI in t or "part1" in t or "stale" in t or "tok" in t for t in texts()),
          "no Bot API path or file name in the panel")
    os.remove(part)
    os.remove(stale)
    cached("slow", make_ipa("Slow"))
    gates["slow"].set()
    await task
    js = staging()
    check(len(js) == 1 and js[0].spec.get("ipa") == "app.ipa" and js[0].id not in app.downloads
          and not app.dl_claims, "download finished: job has its ipa, progress state cleared")

    # ----- add-on downloads after the .ipa show no percentage -----
    gates["slowdeb2"] = asyncio.Event()
    with open(part, "wb") as f:
        f.write(b"\1" * (2 * MB))
    calls.clear()
    task = asyncio.create_task(feed(msg(111, document=doc("u.deb", size=4 * MB, file_id="slowdeb2"))))
    await asyncio.sleep(0.4)
    check(not of_type(EditMessageText) and not any("%" in t for t in texts()),
          "an add-on download shows no percentage")
    check([w for f, w in fetched if f == "slowdeb2"] == [None], "an add-on after the .ipa starts no watcher")
    os.remove(part)
    cached("slowdeb2", b"deb")
    gates["slowdeb2"].set()
    await task
    del app.fetch
    await feed(msg(111, "/cancel"))
    check(not staging(), "slow-download job discarded")

    # ----- RUNNING status with progress renders the stage details -----
    jp = jq.create(JOBS, 111, 111)
    jp.spec.update(panel=9300, ipa_name="Prog.ipa")
    jp.save_spec()
    t0 = time.time()
    jp.set_status(jq.RUNNING, started=t0, stage="unpack", progress={"pct": 42})
    calls.clear()
    app.track(jp.id)
    check(await wait_for(lambda: any("42%" in t for t in texts())), "running panel shows unpack 42%")
    jp.set_status(jq.RUNNING, started=t0, stage="patch",
                  progress={"done": 2, "item": "<b>Tweak\u202e.dylib"})
    got = await wait_for(lambda: any("2 done" in t for t in texts()))
    last = [t for t in texts() if "2 done" in t]
    check(got and "&lt;b&gt;" in last[-1] and "<b>Tweak" not in last[-1] and "\u202e" not in last[-1],
          "patch stage shows the count and the escaped latest item")
    check(got and "100%" in last[-1], "passed unpack stage shows 100%")
    # no edit storm: the worker's progress changes fast, the panel is edited at most every min_edit
    app.min_edit = 0.5
    calls.clear()
    t1 = time.monotonic()
    for i in range(30):
        jp.set_status(jq.RUNNING, started=t0, stage="pack", progress={"pct": i})
        await asyncio.sleep(0.05)
    span = time.monotonic() - t1
    n = len(of_type(EditMessageText))
    check(1 <= n <= span / app.min_edit + 2, f"no edit storm: {n} edits in {span:.1f}s")
    app.min_edit = 0.0
    jp.set_status(jq.FAILED, error="boom", log=[], reason="failed", started=t0, finished=time.time())
    check(await wait_gone(jp.path, tries=200), "progress job cleaned up")

    # ----- a slow upload shows the elapsed time -----
    app.up_tick = 0.05
    ju = jq.create(JOBS, 111, 111)
    ju.spec["panel"] = 9400
    ju.save_spec()
    with open(ju.p("out", "patched.ipa"), "wb") as f:
        f.write(b"patched")
    send_delay[0] = 2.5
    calls.clear()
    ju.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                  finished=time.time(), reason="ok")
    app.track(ju.id)
    check(await wait_gone(ju.path, tries=200), "slow upload delivered")
    send_delay[0] = 0.0
    ticks = [c.text for c in edits_ok() if c.message_id == 9400 and "\u23f1" in (c.text or "")]
    check(len(ticks) >= 2 and len(set(ticks)) == len(ticks),
          f"upload ticker edits the elapsed time while sending ({len(ticks)} edits)")
    check(len(ticks) <= 4, "upload ticker edits only when the text changed")
    check(not app.upload_started, "upload start time cleared after sending")


def live_panels():
    """Message ids of every message the bot sent since calls.clear() (panels with or without a
    keyboard, such as Receiving, and notices) that it never deleted, oldest first."""
    deleted = {c.message_id for c in calls if isinstance(c, DeleteMessage)}
    return [sent_ids[id(c)] for c in calls if isinstance(c, SendMessage)
            and id(c) in sent_ids and sent_ids[id(c)] not in deleted]


async def shortcut_checks(app, feed, check, wait_gone, staging):
    """Reply to start, Patch again, the recipe on disk, and file ids kept out of the logs."""
    import logging
    from aiogram.types import CallbackQuery  # noqa: F401  (keeps the import list honest)
    from bot import janitor
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)  # as main() does
    app.poll = 0.05

    def answers():
        return [(a.text or "", a.show_alert) for a in of_type(AnswerCallbackQuery)]

    def secret(name):
        return f"FILEID-SECRET-{name}-{os.urandom(4).hex()}"

    try:
        check(not staging(), "shortcuts start with no staging job")
        calls.clear()
        await feed(msg(111, "/start"))
        check(any("Reply to an .ipa" in t and "Patch again" in t for t in texts()),
              "/start names both shortcuts")

        # ----- reply to start, no job: a job from the replied .ipa, then the add-on -----
        ipa_id, deb_id = secret("ipa"), secret("deb")
        cached(ipa_id, make_ipa("Rep"))
        cached(deb_id, b"deb")
        calls.clear()
        await feed(msg(111, document=doc("rt.deb", file_id=deb_id),
                       reply_doc=doc("Reply.ipa", file_id=ipa_id)))
        js = staging()
        job = js[0] if js else None
        check(len(js) == 1 and job.spec.get("ipa") == "app.ipa" and job.spec.get("ipa_name") == "Reply.ipa"
              and job.spec.get("files") == ["rt.deb"] and os.path.isfile(job.p("in", "rt.deb")),
              "reply to an .ipa with a .deb: job from the replied .ipa with the .deb added")
        check(job is not None and live_panels() == [job.spec.get("panel")],
              f"reply to start leaves one live panel ({live_panels()})")
        check(job is not None and job.spec.get("sources") == {"app.ipa": ipa_id, "rt.deb": deb_id},
              "file ids of the .ipa and the add-on kept in the job's sources")
        check(any("Added" in t for t in texts()), "reply to start shows the Added notice")

        # ----- reply to start with a staging job: the add-on goes to that job -----
        other_ipa, dy_id = secret("ipa2"), secret("dylib")
        cached(other_ipa, make_ipa("Other"))
        cached(dy_id, b"dy")
        await feed(msg(111, document=doc("rt2.dylib", file_id=dy_id),
                       reply_doc=doc("Other.ipa", file_id=other_ipa)))
        js = staging()
        check(len(js) == 1 and js[0].id == job.id and js[0].spec.get("files") == ["rt.deb", "rt2.dylib"]
              and js[0].spec.get("ipa_name") == "Reply.ipa",
              "reply with a staging job: add-on added to it, the job is not replaced")
        check(not any(isinstance(c, GetFile) and c.file_id == other_ipa for c in calls),
              "reply with a staging job: the replied .ipa is not downloaded")
        big_reply = secret("dylib3")
        cached(big_reply, b"dy")
        calls.clear()
        await feed(msg(111, document=doc("rt3.dylib", file_id=big_reply),
                       reply_doc=doc("Huge.ipa", 5 * 1024**3, file_id=secret("huge"))))
        js = staging()
        check(len(js) == 1 and js[0].id == job.id and "rt3.dylib" in js[0].spec.get("files", [])
              and not any("Too big" in t for t in texts()),
              "reply to an oversized .ipa with a staging job: the add-on still goes to the job")
        await feed(msg(111, "/cancel"))

        # ----- a reply to a non-.ipa message is an ordinary add-on (no job: send the .ipa first) -----
        nd = secret("deb3")
        cached(nd, b"d")
        calls.clear()
        await feed(msg(111, document=doc("n.deb", file_id=nd), reply_doc=doc("t.deb", file_id=secret("x"))))
        check(not staging() and any("first" in t and ".ipa" in t for t in texts()),
              "reply to a non-.ipa: no job, 'send the .ipa first'")

        # ----- a reply that is itself an .ipa is an ordinary .ipa upload -----
        sent_ipa, replied_ipa = secret("ipa4"), secret("ipa5")
        cached(sent_ipa, make_ipa("Sent"))
        cached(replied_ipa, make_ipa("Replied"))
        await feed(msg(111, document=doc("Sent.ipa", file_id=sent_ipa),
                       reply_doc=doc("Replied.ipa", file_id=replied_ipa)))
        js = staging()
        check(len(js) == 1 and js[0].spec.get("ipa_name") == "Sent.ipa" and not js[0].spec.get("files"),
              "reply with an .ipa: the sent .ipa starts the job, as without a reply")
        await feed(msg(111, "/cancel"))

        # ----- a job that finishes leaves a recipe; Patch again restores its setup -----
        ids = {k: secret(k) for k in ("ipa", "deb", "dylib", "plist")}
        cached(ids["ipa"], make_ipa("Again"))
        await feed(msg(111, document=doc("Again.ipa", file_id=ids["ipa"])))
        job = staging()[0]
        tag = ui.tag_of(job.id)
        for name, k, body in (("one.deb", "deb", b"deb"), ("two.dylib", "dylib", b"dy"),
                              ("extra.plist", "plist", plistlib.dumps({"K": 1}))):
            cached(ids[k], body)
            await feed(msg(111, document=doc(name, file_id=ids[k])))
        await feed(cb(111, f"{tag}:t:s:1", job.spec["panel"]))
        await feed(cb(111, f"{tag}:go", job.spec["panel"]))
        job.reload()
        check(job.state == jq.QUEUED, "recipe job queued")
        rpath = os.path.join(JOBS, ".recipes", "111.json")
        check(os.path.isfile(rpath), "queuing a job writes .recipes/<uid>.json")
        if hasattr(os, "getuid"):
            check(os.stat(rpath).st_mode & 0o777 == 0o600, "the recipe file is mode 0600")
        with open(rpath, encoding="utf-8") as f:
            rec = json.load(f)
        check(rec.get("job_id") == job.id and rec["ipa"]["file_id"] == ids["ipa"]
              and sorted(i["name"] for i in rec["items"]) == ["merge.plist", "one.deb", "two.dylib"]
              and rec.get("options") == {"fakesign": True, "thin": True},
              "the recipe holds the ipa, add-ons and options (Thin on: it has tweaks)")
        panel = job.spec["panel"]
        calls.clear()
        with open(job.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        job.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                       finished=time.time(), reason="ok")
        check(await wait_gone(job.path, tries=200), "recipe job delivered")
        data = btn("Patch again")
        check(data == f"{tag}:ra", f"the Done panel has a Patch again button ({data})")

        # the cached copies were moved into the job: the Bot API fetches them again (dylib is gone)
        cached(ids["ipa"], make_ipa("Again"))
        cached(ids["deb"], b"deb")
        cached(ids["plist"], plistlib.dumps({"K": 1}))
        os.remove(paths[ids["dylib"]]) if os.path.exists(paths[ids["dylib"]]) else None
        calls.clear()
        await feed(cb(111, data, panel))
        check(await wait_for(lambda: any("Same setup as last time" in t for t in texts()), tries=200),
              "Patch again shows the 'same setup' notice")
        fetching = [t for t in texts() if "Fetching your add-ons again" in t]
        check(fetching and [f"({i} of 3)" in t for i, t in zip((1, 2, 3), fetching)] == [True] * 3
              and not any("Receiving" in t for t in texts()[texts().index(fetching[0]):]),
              f"while the add-ons come back, Home says which one ({len(fetching)} updates)")
        js = staging()
        nj = js[0] if js else None
        check(nj is not None and nj.id != job.id and nj.state == jq.STAGING and nj.spec.get("ipa") == "app.ipa"
              and nj.spec.get("files") == ["one.deb"] and nj.spec.get("plist") == "merge.plist"
              and nj.spec.get("options") == {"fakesign": True, "thin": True} and nj.spec.get("plist_keys") == 1,
              "Patch again: a new staging job with the same .ipa, add-ons and options (not queued)")
        check(nj is not None and os.path.isfile(nj.p("in", "one.deb")) and os.path.isfile(nj.p("in", "app.ipa")),
              "Patch again: the files are in the new job")
        last = [t for t in texts() if "Same setup" in t]
        check(last and "two.dylib" in last[-1] and "fetch again" in last[-1],
              "a file that can't be fetched again is named in the notice")
        check(nj is not None and live_panels()[-1:] == [nj.spec.get("panel")] and not app.session(111).pending,
              "Patch again: one Home panel, nothing pending")
        check(not [a for a in answers() if a[1]], "Patch again answers without an alert")

        # ----- with add-ons on a staging job, Patch again asks first -----
        calls.clear()
        cached(ids["ipa"], make_ipa("Again"))
        cached(ids["deb"], b"deb")
        cached(ids["plist"], plistlib.dumps({"K": 1}))
        await feed(cb(111, data, panel))
        conf = btn("Yes, replace")
        check(conf == f"{ui.tag_of(nj.id)}:ra!" and staging()[0].id == nj.id,
              "Patch again over a job with add-ons asks to confirm, the job is kept")
        await feed(cb(111, conf, nj.spec["panel"]))
        check(await wait_for(lambda: staging() and staging()[0].id != nj.id
                             and staging()[0].spec.get("files") == ["one.deb"], tries=200),
              "confirming replaces the job with the recipe's setup")
        await wait_for(lambda: not app.tasks, tries=200)
        await feed(msg(111, "/cancel"))

        # ----- the recipe survives a restart: a new App reads .recipes -----
        app2 = App(Config.from_env())
        app2.bot.session = FakeSession()
        app2.poll = 0.05
        r2 = app2.load_recipe(111)
        check(r2 is not None and r2["job_id"] == job.id and r2["ipa"]["file_id"] == ids["ipa"],
              "a new App instance reads the saved recipe")
        cached(ids["ipa"], make_ipa("Again"))
        cached(ids["deb"], b"deb")
        cached(ids["plist"], plistlib.dumps({"K": 1}))
        calls.clear()
        await app2.dp.feed_update(app2.bot, cb(111, data, panel))
        check(await wait_for(lambda: any("Same setup as last time" in t for t in texts()), tries=200),
              "Patch again works after a restart")
        await wait_for(lambda: not app2.tasks, tries=200)
        await app2.dp.feed_update(app2.bot, msg(111, "/cancel"))
        check(not staging(), "restored job discarded")

        # ----- a recipe from before "touched" existed: its Thin choice is kept -----
        rec = json.load(open(rpath, encoding="utf-8"))
        saved_rec = json.dumps(rec)
        rec.pop("touched", None)
        rec["options"] = {"fakesign": True}
        with open(rpath, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        r_old = app2.load_recipe(111)
        check(r_old is not None and r_old["touched"] == ["thin"],
              "an old-format recipe counts its options as set by the user")
        cached(ids["ipa"], make_ipa("Again"))
        cached(ids["deb"], b"deb")
        cached(ids["plist"], plistlib.dumps({"K": 1}))
        await app2.dp.feed_update(app2.bot, cb(111, data, panel))
        check(await wait_for(lambda: staging() and staging()[0].spec.get("files") == ["one.deb"], tries=200),
              "Patch again on an old-format recipe restores the tweak")
        await wait_for(lambda: not app2.tasks, tries=200)
        oj = staging()[0]
        oj.reload()
        check(oj.spec.get("options") == {"fakesign": True},
              "Patch again on an old-format recipe leaves Thin off as it was")
        await app2.dp.feed_update(app2.bot, msg(111, "/cancel"))
        check(not staging(), "old-format restored job discarded")
        with open(rpath, "w", encoding="utf-8") as f:
            f.write(saved_rec)

        # ----- an older Done panel's button: only the latest job can be patched again -----
        cached(ids["ipa"], make_ipa("Again"))
        await feed(msg(111, document=doc("Again.ipa", file_id=ids["ipa"])))
        j3 = staging()[0]
        await feed(cb(111, f"{ui.tag_of(j3.id)}:go", j3.spec["panel"]))
        j3.reload()
        j3.set_status(jq.FAILED, error="boom", log=[], reason="failed", started=time.time() - 2,
                      finished=time.time())
        check(await wait_gone(j3.path, tries=200), "second job failed and cleaned up")
        check(btn("Patch again") == f"{ui.tag_of(j3.id)}:ra", "a failed panel has the Patch again button")
        calls.clear()
        await feed(cb(111, data, panel))
        ans = answers()
        check(ans and ans[-1] == (ui.AGAIN_STALE_ALERT, True) and not staging(),
              "an older Done panel's Patch again answers the only-latest alert")
        check(of_type(EditMessageReplyMarkup), "the stale Patch again button is removed")
        calls.clear()
        await feed(cb(111, "abcdef:ra", panel))
        check(answers() and answers()[-1] == (ui.AGAIN_STALE_ALERT, True), "an unknown tag gets the alert")

        await more_patch_again_checks(app, feed, check, wait_gone, staging, ids, answers)

        # ----- the janitor leaves .recipes alone and expires week-old recipes -----
        rdir = os.path.join(JOBS, ".recipes")
        stale = os.path.join(rdir, "222.json")
        with open(stale, "w") as f:
            f.write("{}")
        week = time.time() - 8 * 86400
        os.utime(stale, (week, week))
        os.utime(rdir, (week, week))
        jan = asyncio.create_task(app.janitor_loop())
        await wait_gone(stale, tries=100)
        jan.cancel()
        try:
            await jan
        except asyncio.CancelledError:
            pass
        check(not os.path.exists(stale) and os.path.isfile(rpath),
              "janitor expires a week-old recipe and keeps the fresh one and the folder")
        check(janitor.sweep_jobs(JOBS, app.cfg.job_ttl, app.cfg.job_timeout) == 0 and os.path.isdir(rdir),
              "sweep_jobs never removes the .recipes folder")
        old_ok = time.time() - 6 * 86400
        os.utime(rpath, (old_ok, old_ok))
        check(janitor.sweep_recipes(JOBS) == 0 and os.path.isfile(rpath), "a 6-day-old recipe is kept")

        # ----- an expired recipe is not used -----
        rec = json.load(open(rpath, encoding="utf-8"))
        rec["saved"] = time.time() - 8 * 86400
        with open(rpath, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        check(app.load_recipe(111) is None, "a recipe saved over 7 days ago is not used")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check("FILEID-SECRET" not in out and "file_id" not in out,
          f"no file id in the logs ({len(out.splitlines())} log lines captured)")



def all_buttons():
    return [b for c in calls if isinstance(c, (SendMessage, EditMessageText)) and c.reply_markup is not None
            for row in c.reply_markup.inline_keyboard for b in row]


async def small_batch_checks(app, feed, check, wait_gone, staging):
    """Thin by default with tweaks, the tweak library, the random bundle-id suffix, the thumbnail."""
    import logging
    from bot import janitor
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    app.poll = 0.05
    ldir = os.path.join(JOBS, ".library")
    lpath = os.path.join(ldir, "111.json")
    macho = b"\xcf\xfa\xed\xfe" + b"\0" * 60
    secrets_seen = []

    def secret(name):
        v = f"FILEID-SECRET-{name}-{os.urandom(4).hex()}"
        secrets_seen.append(v)
        return v

    shown_before = []

    def clear():
        shown_before.append(" ".join(texts()) + " ".join(str(b.callback_data) + b.text for b in all_buttons()))
        calls.clear()

    def answers():
        return [(a.text or "", a.show_alert) for a in of_type(AnswerCallbackQuery)]

    async def settle():
        await wait_for(lambda: not app.tasks, tries=200)

    async def new_job(name="Lib"):
        fid = secret("ipa")
        cached(fid, make_ipa(name))
        await feed(msg(111, document=doc(f"{name}.ipa", file_id=fid)))
        j = staging()[0]
        return j, ui.tag_of(j.id)

    async def press(j, data):
        await feed(cb(111, data, j.spec["panel"]))
        j.reload()

    def library():
        try:
            return json.load(open(lpath, encoding="utf-8"))["items"]
        except (OSError, ValueError, KeyError):
            return []

    try:
        # ----- item 2: Thin turns on with a tweak, unless the user set it by hand -----
        if os.path.exists(lpath):
            os.remove(lpath)
        job, tag = await new_job()
        cyan_id = secret("cyan")
        cached(cyan_id, b"{}")
        await feed(msg(111, document=doc("o.cyan", file_id=cyan_id)))
        job.reload()
        check(not (job.spec.get("options") or {}).get("thin"), "a .cyan alone leaves Thin off")
        await press(job, f"{tag}:p:o")
        thin_btn = [b for b in all_buttons() if "Thin" in b.text]
        check(thin_btn and "recommended" not in thin_btn[-1].text, "no Thin recommendation without tweaks")
        deb1 = secret("deb1")
        cached(deb1, b"deb")
        await feed(msg(111, document=doc("one.deb", file_id=deb1)))
        job.reload()
        check((job.spec.get("options") or {}).get("thin") is True, "adding a .deb turns Thin on")
        clear()
        await press(job, f"{tag}:p:o")
        thin_btn = [b for b in all_buttons() if "Thin" in b.text]
        check(thin_btn and "recommended with tweaks" in thin_btn[-1].text and thin_btn[-1].text.startswith("\u2705"),
              "Options: Thin is on and labelled recommended with tweaks")
        await press(job, f"{tag}:t:q:0")
        check(not (job.spec.get("options") or {}).get("thin") and "thin" in (job.spec.get("touched") or []),
              "Thin turned off by hand is recorded in spec['touched']")
        dy = secret("dy")
        cached(dy, macho)
        await feed(msg(111, document=doc("two.dylib", file_id=dy)))
        job.reload()
        check(not (job.spec.get("options") or {}).get("thin"), "a later tweak leaves a hand-set Thin off")
        await press(job, f"{tag}:t:p:1")
        check((job.spec.get("options") or {}).get("promotion") is True, "a game toggle (120 Hz) turns on")

        # ----- item 3: save to the library -----
        names = (job.spec.get("files") or []) + (job.spec.get("cyan") or [])
        i = names.index("one.deb")
        clear()
        await press(job, f"{tag}:p:f")
        check(btn("\U0001f4be") == f"{tag}:sv:{i}:{ui.h4('one.deb')}", "Add-ons view has a save button per add-on")
        clear()
        await press(job, f"{tag}:sv:{i}:ffff")
        check(library() == [] and not any("Saved" in t or "Already in your library" in t for t in texts()),
              "a save with a wrong name hash is ignored")
        job.reload()
        src_ok = dict(job.spec["sources"])
        job.spec["sources"].pop("one.deb")
        job.save_spec()
        clear()
        await press(job, f"{tag}:sv:{i}:{ui.h4('one.deb')}")
        check(library() == [] and answers() and answers()[-1] == (ui.LIB_NO_SOURCE_ALERT, True),
              "an add-on with no source file id: the send-it-again alert")
        job.reload()
        job.spec["sources"] = src_ok
        job.save_spec()
        real_write = app.write_private
        app.write_private = lambda *a, **k: False
        try:
            clear()
            await press(job, f"{tag}:sv:{i}:{ui.h4('one.deb')}")
        finally:
            app.write_private = real_write
        check(library() == [] and answers() and answers()[-1] == (ui.LIB_SAVE_FAILED_ALERT, True),
              "a library that can't be written: the save-failed alert")
        await press(job, f"{tag}:sv:{i}:{ui.h4('one.deb')}")
        items = library()
        check(len(items) == 1 and items[0]["stored_name"] == "one.deb" and items[0]["file_id"] == deb1
              and items[0]["kind"] == "files" and items[0]["size"] == 3, "save writes .library/111.json")
        if hasattr(os, "getuid"):
            check(os.stat(lpath).st_mode & 0o777 == 0o600, "the library file is mode 0600")
        check(any("Saved" in t and "one.deb" in t for t in texts()), "save shows the Saved notice")
        await press(job, f"{tag}:sv:{i}:{ui.h4('one.deb')}")
        check(len(library()) == 1 and any("Already in your library" in t for t in texts()),
              "saving the same file again changes nothing")
        n_before = len(texts())
        await press(job, f"{tag}:p:h")
        check(btn("Library (1)") == f"{tag}:p:b", "Home shows the Library button with its count")
        await press(job, f"{tag}:p:b")
        iid = items[0]["id"]
        check(btn("one.deb") == f"{tag}:lb:{iid}" and any(b.callback_data == f"{tag}:lr:{iid}" for b in all_buttons()),
              "library view lists the item with add and remove buttons")
        check(any("tweak" in t and "one.deb" in t for t in texts()[n_before:]), "library view shows the kind")

        # ----- item 3: add from the library -----
        await feed(msg(111, "/cancel"))
        job, tag = await new_job("Lib2")
        cached(deb1, b"deb")
        clear()
        await press(job, f"{tag}:p:b")
        await press(job, f"{tag}:lb:{iid}")
        await settle()
        job.reload()
        check(job.spec.get("files") == ["one.deb"] and os.path.isfile(job.p("in", "one.deb"))
              and job.spec.get("sources", {}).get("one.deb") == deb1,
              "adding from the library re-fetches the file into the job")
        check((job.spec.get("options") or {}).get("thin") is True and not app.session(111).pending,
              "a library tweak turns Thin on; nothing pending")
        check(any("one.deb" in t and "Added" in t for t in texts()), "the added notice is shown")
        cached(deb1, b"deb")
        clear()
        await press(job, f"{tag}:lb:{iid}")
        await settle()
        check(any("already" in t.lower() and "one.deb" in t for t in texts()) and job.spec.get("files") == ["one.deb"],
              "adding a library item already in the job is refused as a duplicate")

        # same name, another size: replaces the item
        await feed(msg(111, "/cancel"))
        job, tag = await new_job("Lib3")
        deb2 = secret("deb2")
        cached(deb2, b"deb-v2")
        await feed(msg(111, document=doc("one.deb", file_id=deb2)))
        job.reload()
        await press(job, f"{tag}:sv:0:{ui.h4('one.deb')}")
        items = library()
        check(len(items) == 1 and items[0]["file_id"] == deb2 and items[0]["size"] == 6
              and any("replaced the older one" in t for t in texts()), "same name, new size replaces the item")

        # a failed fetch: the notice, nothing pending, Start usable
        iid = items[0]["id"]
        await press(job, f"{tag}:rm:0:{ui.h4('one.deb')}")
        bad_files.add(deb2)
        clear()
        await press(job, f"{tag}:lb:{iid}")
        await settle()
        bad_files.discard(deb2)
        job.reload()
        check(any("from your library" in t and "one.deb" in t for t in texts()) and not job.spec.get("files")
              and not app.session(111).pending and btn("Start") == f"{tag}:go",
              "a library item that can't be fetched: notice, nothing pending, Start usable")

        # stale, foreign and forged ids
        clear()
        await press(job, f"{tag}:lb:abcdef")
        check(answers() and answers()[-1] == (ui.LIB_STALE_ALERT, True), "an unknown library id: stale alert")
        os.makedirs(ldir, exist_ok=True)
        foreign = secret("foreign")
        with open(os.path.join(ldir, "222.json"), "w", encoding="utf-8") as f:
            json.dump({"user_id": 222, "items": [{"id": "0f0f0f", "name": "x.deb", "stored_name": "x.deb",
                                                  "kind": "files", "size": 1, "file_id": foreign,
                                                  "saved_at": time.time()}]}, f)
        clear()
        await press(job, f"{tag}:lb:0f0f0f")
        check(answers() and answers()[-1] == (ui.LIB_STALE_ALERT, True)
              and not [c for c in of_type(GetFile) if c.file_id == foreign], "another user's library id is refused")
        await press(job, f"{tag}:lr:0f0f0f")
        check(os.path.isfile(os.path.join(ldir, "222.json")), "another user's library is never changed")
        good = open(lpath, encoding="utf-8").read()
        with open(lpath, "w", encoding="utf-8") as f:
            f.write(good.replace('"user_id": 111', '"user_id": 222'))
        check(app.load_library(111) == [], "a library file naming another user is ignored")
        with open(lpath, "w", encoding="utf-8") as f:
            f.write(good)

        # the 20-item cap
        full = [{"id": f"{n:06x}", "name": f"t{n}.dylib", "stored_name": f"t{n}.dylib", "kind": "files",
                 "size": 1, "file_id": secret(f"cap{n}"), "saved_at": time.time()} for n in range(20)]
        with open(lpath, "w", encoding="utf-8") as f:
            json.dump({"user_id": 111, "items": full}, f)
        await feed(msg(111, document=doc("one.deb", file_id=deb2)))
        cached(deb2, b"deb-v2")
        await feed(msg(111, document=doc("one.deb", file_id=deb2)))
        job.reload()
        clear()
        await press(job, f"{tag}:sv:0:{ui.h4('one.deb')}")
        check(len(library()) == 20 and any("library is full" in t for t in texts()), "the 21st item is refused")

        # remove; the button goes away when the library is empty
        with open(lpath, "w", encoding="utf-8") as f:
            json.dump({"user_id": 111, "items": full[:2]}, f)
        clear()
        await press(job, f"{tag}:p:b")
        real_write = app.write_private
        app.write_private = lambda *a, **k: False
        try:
            clear()
            await press(job, f"{tag}:lr:{full[1]['id']}")
        finally:
            app.write_private = real_write
        check(len(library()) == 2 and answers() and answers()[-1] == (ui.LIB_UPDATE_FAILED_ALERT, True),
              "a remove that can't be written: the update-failed alert, the item is still there")
        await press(job, f"{tag}:lr:{full[1]['id']}")
        check([it["id"] for it in library()] == [full[0]["id"]], "removing one of two items keeps the other")
        real_remove = os.remove

        def no_remove(path, *a, **k):
            if os.path.abspath(path) == os.path.abspath(lpath):
                raise PermissionError(13, "denied")
            return real_remove(path, *a, **k)

        os.remove = no_remove
        try:
            clear()
            await press(job, f"{tag}:lr:{full[0]['id']}")
        finally:
            os.remove = real_remove
        check(len(library()) == 1 and answers() and answers()[-1] == (ui.LIB_UPDATE_FAILED_ALERT, True),
              "the last item whose file can't be deleted: the update-failed alert, the item is still there")
        await press(job, f"{tag}:lr:{full[0]['id']}")
        check(library() == [] and any("Removed" in t for t in texts()) and btn("Library") is None,
              "removing the last item: the library is empty and its button is gone")
        clear()
        await press(job, f"{tag}:lr:{full[0]['id']}")
        check(answers() and answers()[-1] == (ui.LIB_STALE_ALERT, True), "removing it twice: stale alert")

        # persists across a restart; the janitor never sweeps it
        await press(job, f"{tag}:sv:0:{ui.h4('one.deb')}")
        app2 = App(Config.from_env())
        check([it["file_id"] for it in app2.load_library(111)] == [deb2], "a new App instance reads the library")
        old = time.time() - 90 * 86400
        os.utime(lpath, (old, old))
        os.utime(ldir, (old, old))
        jan = asyncio.create_task(app.janitor_loop())
        await asyncio.sleep(0.3)
        jan.cancel()
        try:
            await jan
        except asyncio.CancelledError:
            pass
        check(os.path.isfile(lpath) and janitor.sweep_jobs(JOBS, app.cfg.job_ttl, app.cfg.job_timeout) == 0
              and os.path.isfile(lpath), "the janitor never removes the library")

        # ----- item 6: random bundle-id suffix -----
        clear()
        await press(job, f"{tag}:v:b")
        check(btn("Random suffix") == f"{tag}:rb" and any("won't carry over" in t for t in texts()),
              "Bundle ID prompt: Random suffix button and the warning")
        await press(job, f"{tag}:rb")
        b1 = (job.spec.get("options") or {}).get("bundle_id") or ""
        import re as _re
        check(_re.fullmatch(r"com\.example\.demo\.[a-z0-9]{6}", b1) is not None, f"rb sets a suffix ({b1})")
        await press(job, f"{tag}:rb")
        b2 = (job.spec.get("options") or {}).get("bundle_id") or ""
        check(_re.fullmatch(r"com\.example\.demo\.[a-z0-9]{6}", b2) is not None and b1 != b2,
              "pressing again makes a new suffix on the original id")
        check(app.session(111).awaiting == (job.id, "b"), "the Bundle ID prompt stays open")
        await feed(msg(111, "/cancel"))
        nz = secret("nozip")
        cached(nz, b"not a zip")
        await feed(msg(111, document=doc("Bad.ipa", file_id=nz)))
        job = staging()[0]
        tag = ui.tag_of(job.id)
        await press(job, f"{tag}:v:b")
        clear()
        await press(job, f"{tag}:rb")
        check(answers() and answers()[-1] == (ui.RB_UNKNOWN_ALERT, True)
              and "bundle_id" not in (job.spec.get("options") or {}), "unknown original bundle id: alert, no change")
        await feed(msg(111, "/cancel"))

        # ----- item 7: the thumbnail goes with the document when the worker made one -----
        for with_thumb in (True, False):
            jt = jq.create(JOBS, 111, 111)
            jt.spec["panel"] = 9300
            jt.save_spec()
            with open(jt.p("out", "patched.ipa"), "wb") as f:
                f.write(b"patched")
            if with_thumb:
                with open(jt.p("out", "thumb.jpg"), "wb") as f:
                    f.write(b"\xff\xd8\xff\xe0" + b"\0" * 100)
            clear()
            jt.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                          finished=time.time(), reason="ok")
            app.track(jt.id)
            check(await wait_gone(jt.path, tries=200), "thumbnail job delivered")
            sd = of_type(SendDocument)
            got = sd[-1].thumbnail if sd else "missing"
            if with_thumb:
                check(got is not None and got != "missing", "SendDocument carries the thumbnail when out/thumb.jpg exists")
            else:
                check(sd and got is None, "no thumbnail when there is no out/thumb.jpg")
        jt = jq.create(JOBS, 111, 111)
        with open(jt.p("out", "thumb.jpg"), "wb") as f:
            f.write(b"\x89PNG" + b"\0" * 10)
        check(App.thumbnail(jt) is None, "a thumb.jpg that is not a JPEG is not sent")
        with open(jt.p("out", "thumb.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff" + b"\0" * (200 * 1024))
        check(App.thumbnail(jt) is None, "a thumb.jpg over 200 KB is not sent")
        jt.delete()

        # ----- file ids never reach a rendered text or a button -----
        clear()
        shown = " ".join(shown_before)
        check(not any(v in shown for v in secrets_seen) and "FILEID-SECRET" not in shown,
              "no library file id in any panel text or button")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check("FILEID-SECRET" not in out and "file_id" not in out,
          f"small batch: no file id in the logs ({len(out.splitlines())} log lines captured)")


async def command_checks(app, feed, check, wait_gone, staging):
    """Reply commands: library tweaks and options named in a message, the rename prompt, /library."""
    app.wait_poll = 0.02
    import logging
    import re as _re
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    app.poll = 0.05
    ldir = os.path.join(JOBS, ".library")
    lpath = os.path.join(ldir, "111.json")
    macho = b"\xcf\xfa\xed\xfe" + b"\0" * 60
    seen = []

    def secret(name):
        v = f"FILEID-SECRET-{name}-{os.urandom(4).hex()}"
        seen.append(v)
        return v

    shown = []

    def clear():
        shown.append(" ".join(texts()) + " ".join(str(b.callback_data) + b.text for b in all_buttons()))
        calls.clear()

    def answers():
        return [(a.text or "", a.show_alert) for a in of_type(AnswerCallbackQuery)]

    def library():
        try:
            return json.load(open(lpath, encoding="utf-8"))["items"]
        except (OSError, ValueError, KeyError):
            return []

    def mine(state):
        return [j for j in jq.all_jobs(JOBS) if j.spec.get("user_id") == 111 and j.state == state]

    async def cancel_all():
        for j in mine(jq.QUEUED):
            await feed(msg(111, "/cancel"))
            check(await wait_gone(j.path, tries=200), "queued command job cancelled and cleaned up")
        if staging():
            await feed(msg(111, "/cancel"))

    def reply_ipa(name="Cmd"):
        recache()
        fid = secret("ipa")
        cached(fid, make_ipa(name))
        return doc(f"{name}.ipa", file_id=fid)

    lib_ids = {}

    def recache():
        """The fake GetFile moves the cached file into the job: put the library files back."""
        for fid_, body_ in ((lib_ids.get("igg"), macho), (lib_ids.get("esp"), b"deb")):
            if fid_:
                cached(fid_, body_)

    async def press(j, data):
        await feed(cb(111, data, j.spec["panel"]))
        j.reload()

    try:
        await cancel_all()
        # ----- storage: an item saved before commands existed gets one on load, written back -----
        igg_id, esp_id = secret("igg"), secret("esp")
        lib_ids.update(igg=igg_id, esp=esp_id)
        recache()
        os.makedirs(ldir, exist_ok=True)
        with open(lpath, "w", encoding="utf-8") as f:
            json.dump({"user_id": 111, "items": [
                {"id": "a1a1a1", "name": "iGameGod.dylib", "stored_name": "iGameGod.dylib", "kind": "files",
                 "size": len(macho), "file_id": igg_id, "saved_at": time.time()},
                {"id": "b2b2b2", "name": "esp_1.0_iphoneos-arm.deb", "stored_name": "esp_1.0_iphoneos-arm.deb",
                 "kind": "files", "size": 3, "file_id": esp_id, "saved_at": time.time(), "cmd": "esp"},
                {"id": "c3c3c3", "name": "thin.deb", "stored_name": "thin.deb", "kind": "files", "size": 3,
                 "file_id": esp_id, "saved_at": time.time(), "cmd": "thin"}]}, f)
        items = app.load_library(111)
        check([it["cmd"] for it in items] == ["igg", "esp", "thin2"],
              f"library commands: derived, kept, reserved one re-derived ({[it['cmd'] for it in items]})")
        check([it.get("cmd") for it in library()] == ["igg", "esp", "thin2"], "the migration is written back")

        # ----- /library: the listing -----
        clear()
        await feed(msg(111, "/library"))
        t = texts()
        check(t and "/igg" in t[-1] and "/esp" in t[-1] and "/thin" in t[-1] and "/randomid" in t[-1]
              and "iGameGod.dylib" in t[-1] and ui.ulen(t[-1]) <= 4096, "/library lists library and option commands")
        check(not staging(), "/library opens no job")

        # ----- no job and no reply: the listing, nothing else -----
        clear()
        await feed(msg(111, "/igg /thin"))
        t = texts()
        check(t and "/igg" in t[-1] and "/nolimits" in t[-1] and not staging() and not mine(jq.QUEUED),
              "commands with no job and no reply: the /library listing")

        # ----- reply to an .ipa: a job with the library item and the option, started at once -----
        clear()
        await feed(msg(111, "/igg /thin", reply_doc=reply_ipa()))
        q = mine(jq.QUEUED)
        j = q[0] if q else None
        check(len(q) == 1 and j.spec.get("files") == ["iGameGod.dylib"] and (j.spec.get("options") or {}).get("thin")
              and "thin" in (j.spec.get("touched") or [])
              and os.path.isfile(j.p("in", "iGameGod.dylib")) and not staging(),
              "reply /igg /thin to an .ipa: the library item and Thin (set by the command), queued at once")
        check(j is not None and j.spec.get("sources", {}).get("iGameGod.dylib") == igg_id,
              "the library item's file id is the job's source")
        check(any("Starting with" in x and "/igg" in x and "/thin" in x for x in texts()),
              "the Queued panel names the commands it started with")
        check(not app.session(111).pending, "nothing left pending after a command start")

        # ----- with a queued job: the usual busy notice -----
        clear()
        await feed(msg(111, "/esp"))
        check(any("already have a job" in x for x in texts()) and len(mine(jq.QUEUED)) == 1,
              "commands with a queued job: 'already have a job'")
        await cancel_all()

        # ----- an unknown command: the job is made but not started; the notice names it -----
        clear()
        await feed(msg(111, "/igg /nope", reply_doc=reply_ipa()))
        js = staging()
        check(len(js) == 1 and js[0].spec.get("files") == ["iGameGod.dylib"] and not mine(jq.QUEUED),
              "unknown command: job made with the known tweak, not started")
        check(any("/nope" in x and "Not started" in x for x in texts()), "the notice names the unknown command")
        await cancel_all()

        # ----- a tweak that can't be fetched: not started -----
        bad_files.add(igg_id)
        clear()
        await feed(msg(111, "/igg /thin", reply_doc=reply_ipa()))
        bad_files.discard(igg_id)
        js = staging()
        check(len(js) == 1 and not js[0].spec.get("files") and not mine(jq.QUEUED)
              and (js[0].spec.get("options") or {}).get("thin"),
              "a library item that can't be fetched: options applied, not started")
        check(any("Couldn't fetch" in x and "/igg" in x for x in texts()) and not app.session(111).pending,
              "the fetch failure is named, nothing pending")
        # ----- a staging job: commands go to it and it is not started -----
        clear()
        recache()
        await feed(msg(111, "/igg\n/120hz"))
        js = staging()
        check(len(js) == 1 and js[0].spec.get("files") == ["iGameGod.dylib"]
              and (js[0].spec.get("options") or {}).get("promotion") is True and not mine(jq.QUEUED),
              "staging job + /igg /120hz: added and applied, not started")
        check(any("Applied" in x and "/igg" in x for x in texts()), "the Applied notice names the commands")
        await feed(msg(111, "/igg"))
        check(staging() and staging()[0].spec.get("files") == ["iGameGod.dylib"],
              "naming a tweak already in the job adds nothing")
        await feed(msg(111, "/randomid"))
        b = (staging()[0].spec.get("options") or {}).get("bundle_id") or ""
        check(_re.fullmatch(r"com\.example\.demo\.[a-z0-9]{6}", b) is not None, f"/randomid sets a suffix ({b})")

        # ----- the bot's own commands inside a command message: the same in any position -----
        before = staging()[0].id
        for text in ("/cancel /igg", "/igg /cancel", "/CANCEL /igg"):
            clear()
            await feed(msg(111, text))
            check(staging() and staging()[0].id == before and not mine(jq.QUEUED)
                  and any("/cancel" in x and "on its own" in x for x in texts()),
                  f"{text!r}: the job is kept, the notice says /cancel goes alone")
        for text in ("/library /igg", "/igg /library", "/status /go", "/help /go"):
            clear()
            await feed(msg(111, text))
            check(staging() and staging()[0].id == before and not mine(jq.QUEUED)
                  and any("on its own" in x for x in texts())
                  and any("Not started" in x for x in texts()) == ("/go" in text),
                  f"{text!r}: handled as commands, the bot's own command named as one to send alone")
        clear()
        await feed(msg(111, "/STATUS"))
        check(staging() and staging()[0].id == before
              and not any("on its own" in x or "don't know" in x for x in texts())
              and any(isinstance(c, SendMessage) for c in calls), "/STATUS alone works like /status")
        clear()
        await feed(msg(111, "/START"))
        check(any(x == ui.welcome(app.limits()) for x in texts()), "/START alone works like /start")

        # ----- a reply to another .ipa while a job is set up: the commands go to that job -----
        before = staging()[0].id
        other = reply_ipa("Other")
        clear()
        await feed(msg(111, "/esp", reply_doc=other))
        js = staging()
        check(len(js) == 1 and js[0].id == before and "esp_1.0_iphoneos-arm.deb" in (js[0].spec.get("files") or [])
              and not mine(jq.QUEUED) and not any(isinstance(c, GetFile) and c.file_id == other["file_id"]
                                                  for c in calls),
              "reply with a staging job: commands go to it, the replied .ipa is not fetched, not started")
        j = js[0]
        await press(j, f"{ui.tag_of(j.id)}:rm:{(j.spec.get('files') or []).index('esp_1.0_iphoneos-arm.deb')}:"
                       f"{ui.h4('esp_1.0_iphoneos-arm.deb')}")

        # ----- a value prompt is open: a command message still counts as commands -----
        j = staging()[0]
        await press(j, f"{ui.tag_of(j.id)}:v:n")
        recache()
        await feed(msg(111, "/esp"))
        j.reload()
        check("esp_1.0_iphoneos-arm.deb" in (j.spec.get("files") or []) and "name" not in (j.spec.get("options") or {}),
              "with the name prompt open, /esp adds the tweak (not a new app name)")

        # ----- the rename prompt -----
        clear()
        await press(j, f"{ui.tag_of(j.id)}:p:b")
        check(any(b_.callback_data == f"{ui.tag_of(j.id)}:lc:a1a1a1" for b_ in all_buttons())
              and any("/igg" in x for x in texts()), "library view shows each command and a rename button")
        await press(j, f"{ui.tag_of(j.id)}:lc:a1a1a1")
        check(any("Send the new command name" in x for x in texts()), "the rename prompt asks for the name")
        for typed, want in (("/thin", "own commands"), ("esp", "already used"), ("x", "won't work")):
            clear()
            await feed(msg(111, typed))
            check(any(want in x for x in texts()) and library()[0]["cmd"] == "igg",
                  f"rename to {typed!r} refused ({want})")
        clear()
        await feed(msg(111, "/GG_2"))
        check(library()[0]["cmd"] == "gg_2" and any("Renamed" in x for x in texts())
              and app.session(111).awaiting is None, "a valid rename is saved and the prompt closes")
        # ----- the rename prompt open: a message naming several commands runs them -----
        await press(j, f"{ui.tag_of(j.id)}:lc:b2b2b2")
        clear()
        await feed(msg(111, "/gg_2 /noext"))
        j.reload()
        check((j.spec.get("options") or {}).get("remove_extensions") is True and library()[1]["cmd"] == "esp"
              and app.session(111).awaiting is None and not any("won't work" in x for x in texts()),
              "rename prompt open + '/gg_2 /noext': the commands run, no rename")
        clear()
        await press(j, f"{ui.tag_of(j.id)}:lc:dddddd")
        check(answers() and answers()[-1] == (ui.LIB_STALE_ALERT, True), "renaming an unknown item: stale alert")

        # ----- /go starts a staging job; the old name is unknown now -----
        clear()
        recache()
        await feed(msg(111, "/gg_2 /go"))
        check(len(mine(jq.QUEUED)) == 1 and not staging(), "/gg_2 /go starts the staging job")
        await cancel_all()
        clear()
        await feed(msg(111, "/igg", reply_doc=reply_ipa()))
        check(staging() and not mine(jq.QUEUED) and any("/igg" in x and "Not started" in x for x in texts()),
              "the old command name is unknown after a rename")
        clear()
        await feed(msg(111, "/go"))
        check(len(mine(jq.QUEUED)) == 1 and not staging() and not any("/?" in x for x in texts()),
              "a bare /go starts the staging job (no empty command list on the panel)")
        await cancel_all()

        # ----- /go while the .ipa is still arriving: it starts once the .ipa is in -----
        slow_ipa = secret("slowipa")
        cached(slow_ipa, make_ipa("Slow"))
        gate = gates[slow_ipa] = asyncio.Event()
        recache()
        up = asyncio.create_task(feed(msg(111, document=doc("Slow.ipa", file_id=slow_ipa))))
        check(await wait_for(lambda: bool(staging())), "a slow .ipa opens a staging job")
        clear()
        go = asyncio.create_task(feed(msg(111, "/gg_2 /go")))
        check(await wait_for(lambda: any("as soon as everything has arrived" in x for x in texts())),
              "/gg_2 /go during the download: the panel says it starts once everything is in")
        check(not mine(jq.QUEUED) and not go.done(), "not started before the .ipa is in")
        gate.set()
        await up
        await go
        gates.pop(slow_ipa, None)
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec.get("files") == ["iGameGod.dylib"] and not staging()
              and not any("Not started" in x for x in texts()),
              "/gg_2 /go during the download: started with the tweak once the .ipa arrived")
        await cancel_all()

        # ----- the same reply sent twice: one job, started once its tweak is in -----
        recache()
        dbl = reply_ipa("Twice")
        g_ipa = gates[dbl["file_id"]] = asyncio.Event()
        g_igg = gates[igg_id] = asyncio.Event()
        clear()
        first = asyncio.create_task(feed(msg(111, "/gg_2 /thin", reply_doc=dbl)))
        check(await wait_for(lambda: bool(staging())), "first reply opened the job")
        second = asyncio.create_task(feed(msg(111, "/gg_2 /thin", reply_doc=dbl)))
        check(await wait_for(lambda: any(k[1] == "iGameGod.dylib" for k in app.session(111).pending)),
              "second reply reserved the tweak for the same job")
        g_ipa.set()
        await asyncio.sleep(0.2)
        check(not mine(jq.QUEUED), "not started while the tweak is still on its way")
        g_igg.set()
        await first
        await second
        gates.pop(dbl["file_id"], None)
        gates.pop(igg_id, None)
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec.get("files") == ["iGameGod.dylib"] and not staging()
              and not any("Already added" in x or "Not started" in x for x in texts())
              and not app.session(111).pending,
              "the same reply twice: one job with the tweak, started, no duplicate notice")
        await cancel_all()

        # ----- the same reply twice, and the other message's fetch fails: not started -----
        recache()
        dbl = reply_ipa("Lost")
        g_ipa = gates[dbl["file_id"]] = asyncio.Event()
        g_igg = gates[igg_id] = asyncio.Event()
        clear()
        first = asyncio.create_task(feed(msg(111, "/gg_2", reply_doc=dbl)))
        check(await wait_for(lambda: bool(staging())), "first reply opened the job (lost tweak)")
        second = asyncio.create_task(feed(msg(111, "/gg_2", reply_doc=dbl)))
        check(await wait_for(lambda: any(k[1] == "iGameGod.dylib" for k in app.session(111).pending)),
              "second reply reserved the tweak (lost tweak)")
        g_ipa.set()
        check(await wait_for(lambda: any("as soon as everything has arrived" in x for x in texts())),
              "the first reply waits for the tweak on its way")
        paths.pop(igg_id, None)  # the gated fetch now fails
        g_igg.set()
        await first
        await second
        gates.pop(dbl["file_id"], None)
        gates.pop(igg_id, None)
        last = texts()[-1] if texts() else ""
        check(staging() and not mine(jq.QUEUED) and not staging()[0].spec.get("files")
              and not app.session(111).pending
              and any("Couldn't fetch" in x and "/gg_2" in x and "Not started" in x for x in texts()),
              "the tweak the other message fetched failed: named, not started, nothing pending")
        await cancel_all()
        recache()

        # ----- /go while the .ipa never arrives in time: 'still receiving', not 'fix the above' -----
        from bot import main as bot_main
        old_wait = bot_main.COMMANDS_WAIT_SEC
        slow_ipa = secret("slowipa2")
        cached(slow_ipa, make_ipa("Slow2"))
        gate = gates[slow_ipa] = asyncio.Event()
        up = asyncio.create_task(feed(msg(111, document=doc("Slow2.ipa", file_id=slow_ipa))))
        check(await wait_for(lambda: bool(staging())), "a slow .ipa opens a staging job (timeout)")
        bot_main.COMMANDS_WAIT_SEC = 0.1
        try:
            clear()
            await feed(msg(111, "/noext /go"))
        finally:
            bot_main.COMMANDS_WAIT_SEC = old_wait
        check(staging() and not mine(jq.QUEUED)
              and any("Still receiving" in x for x in texts())
              and not any("fix the above" in x or "Not started" in x for x in texts()),
              "/go that waited too long: 'still receiving', not started, nothing to fix")
        gate.set()
        await up
        gates.pop(slow_ipa, None)
        await cancel_all()

        # ----- the same reason for every tweak is said once -----
        recache()
        await feed(msg(111, document=doc("Disk.ipa", file_id=reply_ipa("Disk")["file_id"])))
        check(staging() and staging()[0].spec.get("ipa"), "a staging job for the low-disk check")
        app.disk_ok = lambda: False
        try:
            clear()
            await feed(msg(111, "/gg_2 /esp"))
        finally:
            del app.disk_ok
        last = texts()[-1] if texts() else ""
        check(last.count("low on disk") == 1 and not staging()[0].spec.get("files"),
              f"low disk for two tweaks: said once ({last.count('low on disk')})")
        await cancel_all()
        recache()

        # ----- /name@botusername is accepted; another bot's name and mixed text are not commands -----
        clear()
        await feed(msg(111, f"/gg_2@{BOT_USERNAME} /thin", reply_doc=reply_ipa()))
        check(len(mine(jq.QUEUED)) == 1, "/gg_2@botusername is accepted")
        await cancel_all()
        for text in ("/gg_2@other_bot", "/gg_2 please"):
            clear()
            await feed(msg(111, text, reply_doc=reply_ipa()))
            check(not staging() and not mine(jq.QUEUED) and any("Nothing in progress" in x for x in texts()),
                  f"{text!r} is not a command message")

        # ----- /randomid without a readable bundle id: reported, not started -----
        nz = secret("nozip")
        cached(nz, b"not a zip")
        clear()
        await feed(msg(111, "/randomid", reply_doc=doc("Bad.ipa", file_id=nz)))
        check(staging() and not mine(jq.QUEUED) and any("/randomid" in x and "bundle ID" in x for x in texts()),
              "/randomid with no bundle id: reported, not started")
        # ----- saving to the library derives a command -----
        thin_id = secret("thin")
        cached(thin_id, macho)
        await feed(msg(111, document=doc("thin.dylib", file_id=thin_id)))
        j = staging()[0]
        names = (j.spec.get("files") or [])
        await press(j, f"{ui.tag_of(j.id)}:sv:{names.index('thin.dylib')}:{ui.h4('thin.dylib')}")
        got = [it.get("cmd") for it in library() if it["stored_name"] == "thin.dylib"]
        check(got and got[0] not in ("thin",) and _re.fullmatch(r"thin\d+", got[0]),
              f"a saved tweak named like an option gets a numbered command ({got})")
        await cancel_all()

        clear()
        out = " ".join(shown)
        check(not any(v in out for v in seen) and "FILEID-SECRET" not in out,
              "no file id in any command reply, panel text or button")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check("FILEID-SECRET" not in out and "file_id" not in out,
          f"commands: no file id in the logs ({len(out.splitlines())} log lines captured)")


async def more_patch_again_checks(app, feed, check, wait_gone, staging, ids, answers):
    """Patch again after a cancel, a double tap, work in flight, an unfetchable .ipa, a failed upload."""
    rpath = os.path.join(JOBS, ".recipes", "111.json")

    def recache():
        cached(ids["ipa"], make_ipa("Again"))

    async def settle():
        await wait_for(lambda: not app.tasks, tries=200)

    async def queue_and_finish(sent=True):
        """Upload the recipe .ipa, Start it and let the worker 'finish' it. Returns (job, its tag)."""
        recache()
        await feed(msg(111, document=doc("Again.ipa", file_id=ids["ipa"])))
        j = staging()[0]
        await feed(cb(111, f"{ui.tag_of(j.id)}:go", j.spec["panel"]))
        j.reload()
        with open(j.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        j.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                     finished=time.time(), reason="ok")
        check(await wait_gone(j.path, tries=200), "finished job delivered and cleaned up")
        return j, ui.tag_of(j.id)

    # ----- a cancel after Start keeps Patch again working (the cancelled panel carries it) -----
    recache()
    last = json.load(open(rpath, encoding="utf-8"))
    calls.clear()
    await feed(cb(111, f"{ui.tag_of(last['job_id'])}:ra", 7))
    await settle()
    jj = staging()[0] if staging() else None
    check(jj is not None and jj.spec.get("ipa") == "app.ipa", "Patch again from the latest failed panel")
    await feed(cb(111, f"{ui.tag_of(jj.id)}:go", jj.spec["panel"]))
    jj.reload()
    check(jj.state == jq.QUEUED and json.load(open(rpath, encoding="utf-8"))["job_id"] == jj.id,
          "starting it makes it the recipe")
    calls.clear()
    await feed(msg(111, "/cancel"))
    check(await wait_gone(jj.path, tries=200), "the queued job is cancelled and cleaned up")
    check(any("Cancelled" in t for t in texts()) and btn("Patch again") == f"{ui.tag_of(jj.id)}:ra",
          "a job cancelled after Start shows Patch again on its Cancelled panel")
    recache()
    calls.clear()
    await feed(cb(111, f"{ui.tag_of(jj.id)}:ra", 7))
    check(await wait_for(lambda: any("Same setup as last time" in t for t in texts()), tries=200),
          "the cancelled panel's Patch again restores the setup")
    check(not [a for a in answers() if a[1]], "no stale alert after a cancel")
    await settle()
    await feed(msg(111, "/cancel"))
    check(not staging(), "restored job discarded")

    # ----- a double tap: the second press leaves the restore alone -----
    tag = ui.tag_of(jj.id)
    recache()
    gate = gates[ids["ipa"]] = asyncio.Event()
    calls.clear()
    await feed(cb(111, f"{tag}:ra", 7))
    await feed(cb(111, f"{tag}:ra", 7))
    js = staging()
    check(len(js) == 1 and not any("Cancelled" in t for t in texts()),
          "double tap on Patch again: one staging job, nothing cancelled")
    n_get = lambda: len([c for c in of_type(GetFile) if c.file_id == ids["ipa"]])  # noqa: E731
    await wait_for(lambda: n_get() >= 1, tries=100)
    await asyncio.sleep(0.2)
    check(n_get() == 1, f"double tap on Patch again: the .ipa is fetched once ({n_get()})")
    gate.set()
    gates.pop(ids["ipa"], None)
    await settle()
    js = staging()
    check(len(js) == 1 and js[0].spec.get("ipa") == "app.ipa"
          and any("Same setup as last time" in t for t in texts()), "double tap: the restore finishes")
    check(live_panels() == [js[0].spec.get("panel")], f"double tap leaves one live panel ({live_panels()})")
    check(not app.restoring and not app.session(111).pending, "restore bookkeeping cleared")

    # ----- an add-on still downloading counts as work: Patch again asks first -----
    slow = "FILEID-SECRET-slowdeb"
    cached(slow, b"deb")
    gate = gates[slow] = asyncio.Event()
    t = asyncio.create_task(feed(msg(111, document=doc("slow.deb", file_id=slow))))
    await wait_for(lambda: app.session(111).pending, tries=100)
    job = staging()[0]
    calls.clear()
    await feed(cb(111, f"{tag}:ra", 7))
    check(btn("Yes, replace") == f"{ui.tag_of(job.id)}:ra!" and staging()[0].id == job.id
          and not any("Cancelled" in t for t in texts()),
          "Patch again over a job with an add-on in flight asks to confirm, the job is kept")
    gate.set()
    gates.pop(slow, None)
    await t
    check("slow.deb" in (staging()[0].spec.get("files") or []), "the in-flight add-on still lands")
    await feed(msg(111, "/cancel"))

    # ----- a job still receiving its .ipa: Patch again answers an alert and leaves it -----
    other = "FILEID-SECRET-recv"
    cached(other, make_ipa("Recv"))
    gate = gates[other] = asyncio.Event()
    t = asyncio.create_task(feed(msg(111, document=doc("Recv.ipa", file_id=other))))
    await wait_for(lambda: staging(), tries=100)
    job = staging()[0]
    calls.clear()
    await feed(cb(111, f"{tag}:ra", 7))
    check(answers() and answers()[-1] == (ui.AGAIN_RECEIVING_ALERT, True) and staging()[0].id == job.id,
          "Patch again while an .ipa is arriving: alert, the job is kept")
    gate.set()
    gates.pop(other, None)
    await t
    check(staging() and staging()[0].spec.get("ipa") == "app.ipa", "the arriving .ipa lands")
    await feed(msg(111, "/cancel"))

    # ----- an add-on that couldn't be restored and is re-sent while a later one is still restoring:
    #       the restore's clean-up must not drop the user's own in-flight upload (review on PR #9) -----
    recache()
    r = json.load(open(rpath, encoding="utf-8"))
    macho = b"\xcf\xfa\xed\xfe" + b"\0" * 60
    gone, later, resent = "FILEID-SECRET-gone", "FILEID-SECRET-later", "FILEID-SECRET-resent"
    r["items"] = [{"kind": "files", "name": "gone.dylib", "file_id": gone},
                  {"kind": "files", "name": "later.dylib", "file_id": later}]
    r["saved"] = time.time()
    with open(rpath, "w", encoding="utf-8") as f:
        json.dump(r, f)
    bad_files.add(gone)
    cached(later, macho)
    cached(resent, macho)
    g_later = gates[later] = asyncio.Event()
    g_resent = gates[resent] = asyncio.Event()
    await feed(cb(111, f"{ui.tag_of(r['job_id'])}:ra", 7))
    await wait_for(lambda: staging() and (staging()[0].id, "later.dylib") in app.session(111).pending
                   and (staging()[0].id, "gone.dylib") not in app.session(111).pending, tries=200)
    job = staging()[0]
    t = asyncio.create_task(feed(msg(111, document=doc("gone.dylib", file_id=resent))))
    await wait_for(lambda: (job.id, "gone.dylib") in app.session(111).pending, tries=200)
    g_later.set()
    await wait_for(lambda: job.id not in app.restoring, tries=200)
    check((job.id, "gone.dylib") in app.session(111).pending,
          "the restore's clean-up keeps the user's re-sent upload reserved")
    g_resent.set()
    await t
    job.reload()
    check(set(job.spec.get("files") or []) == {"later.dylib", "gone.dylib"},
          f"the re-sent add-on lands next to the restored one ({job.spec.get('files')})")
    for fid_ in (later, resent):
        gates.pop(fid_, None)
    bad_files.discard(gone)
    await settle()
    await feed(msg(111, "/cancel"))

    # ----- the recipe's .ipa can't be fetched again: no job is left, the panel says so -----
    for how in ("telegram error", "file gone"):
        if how == "telegram error":
            recache()
            bad_files.add(ids["ipa"])
        else:
            p = paths.get(ids["ipa"])
            if p and os.path.exists(p):
                os.remove(p)
        calls.clear()
        await feed(cb(111, f"{tag}:ra", 7))
        await settle()
        bad_files.discard(ids["ipa"])
        check(not staging() and not app.session(111).pending and not app.restoring,
              f"unfetchable .ipa ({how}): no staging job, nothing pending")
        check(any("Couldn't receive" in t for t in texts()), f"unfetchable .ipa ({how}): the panel says so")
        check(not any("Same setup" in t for t in texts()), f"unfetchable .ipa ({how}): no 'same setup' notice")

    # ----- a result that can't be sent keeps the Patch again button -----
    fail_send[0] = 1
    calls.clear()
    j, jtag = await queue_and_finish()
    check(any("couldn't be sent" in t for t in texts()) and btn("Patch again") == f"{jtag}:ra",
          "the 'couldn't be sent' panel has the Patch again button")
    recache()
    calls.clear()
    await feed(cb(111, f"{jtag}:ra", 7))
    check(await wait_for(lambda: any("Same setup as last time" in t for t in texts()), tries=200),
          "Patch again works from the 'couldn't be sent' panel")
    await settle()
    await feed(msg(111, "/cancel"))

    # ----- the last-resort message (no panel edit worked) keeps it too -----
    tries = app.final_tries
    app.final_tries = 0
    try:
        for sent in (True, False):
            fail_send[0] = 0 if sent else 1
            calls.clear()
            j, jtag = await queue_and_finish()
            last_msg = [c for c in of_type(SendMessage)][-1:]
            want = ui.DONE_ABOVE if sent else ui.UPLOAD_FAILED
            check(last_msg and last_msg[0].text == want and last_msg[0].reply_markup is not None
                  and last_msg[0].reply_markup.inline_keyboard[0][0].callback_data == f"{jtag}:ra",
                  f"the last-resort message ({'sent' if sent else 'not sent'}) has Patch again")
    finally:
        app.final_tries = tries
        fail_send[0] = 0



async def preset_checks(app, feed, check, wait_gone, staging):
    """Presets (save, apply, default and per-app auto-apply, delete, rename, commands), the
    'already contains' card line and the checks on the Done panel."""
    import logging
    from bot import janitor
    from common import options as opt
    app.wait_poll = 0.02
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    app.poll = 0.05
    ldir, pdir = os.path.join(JOBS, ".library"), os.path.join(JOBS, ".presets")
    lpath, ppath = os.path.join(ldir, "111.json"), os.path.join(pdir, "111.json")
    macho = b"\xcf\xfa\xed\xfe" + b"\0" * 60
    code = {v: k for k, v in opt.SHORT.items()}
    seen, shown = [], []

    def secret(name):
        v = f"FILEID-SECRET-{name}-{os.urandom(4).hex()}"
        seen.append(v)
        return v

    def clear():
        shown.append(" ".join(texts()) + " ".join(str(b.callback_data) + b.text for b in all_buttons()))
        calls.clear()

    def answers():
        return [(a.text or "", a.show_alert) for a in of_type(AnswerCallbackQuery)]

    def presets():
        try:
            return json.load(open(ppath, encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def plist():
        return presets().get("presets") or []

    def by_name(name):
        return next((p for p in plist() if p.get("name") == name), None)

    def mine(state):
        return [j for j in jq.all_jobs(JOBS) if j.spec.get("user_id") == 111 and j.state == state]

    async def settle():
        await wait_for(lambda: not app.tasks, tries=200)

    speed_id = secret("speed")

    def recache():
        cached(speed_id, macho)

    async def new_job(name, bundle, extra=()):
        recache()
        fid = secret("ipa")
        cached(fid, make_ipa(name, bundle, extra))
        clear()
        await feed(msg(111, document=doc(f"{name}.ipa", file_id=fid)))
        await settle()
        j = staging()[0]
        return j, ui.tag_of(j.id)

    async def press(j, data):
        await feed(cb(111, data, j.spec["panel"]))
        await settle()
        j.reload()

    async def cancel_all():
        for j in mine(jq.QUEUED):
            await feed(msg(111, "/cancel"))
            check(await wait_gone(j.path, tries=200), "queued preset job cancelled and cleaned up")
        if staging():
            await feed(msg(111, "/cancel"))

    def reply_ipa(name, bundle):
        recache()
        fid = secret("ipa")
        cached(fid, make_ipa(name, bundle))
        return doc(f"{name}.ipa", file_id=fid)

    try:
        await cancel_all()
        for path in (lpath, ppath):
            if os.path.exists(path):
                os.remove(path)
        os.makedirs(ldir, exist_ok=True)
        with open(lpath, "w", encoding="utf-8") as f:
            json.dump({"user_id": 111, "items": [
                {"id": "d4d4d4", "name": "Speed.dylib", "stored_name": "Speed.dylib", "kind": "files",
                 "size": len(macho), "file_id": speed_id, "saved_at": time.time(), "cmd": "speed"}]}, f)

        # ----- no presets yet: nothing applied; Home shows the Presets button -----
        j, tag = await new_job("PresetOne", "com.example.one")
        check(not any("Applied" in t for t in texts()) and not (j.spec.get("options") or {}),
              "no presets: a new .ipa gets nothing applied")
        check(btn("Presets (0)") == f"{tag}:p:s", "Home shows the Presets button with its count")

        # ----- set up a job and save it as a preset -----
        await press(j, f"{tag}:lb:d4d4d4")
        other = secret("other")
        cached(other, b"deb")
        await feed(msg(111, document=doc("Other.deb", file_id=other)))
        j.reload()
        await press(j, f"{tag}:t:{code['fakesign']}:1")
        await press(j, f"{tag}:t:{code['thin']}:0")
        await press(j, f"{tag}:v:n")
        await feed(msg(111, "Renamed"))
        j.reload()
        check(j.spec.get("files") == ["Speed.dylib", "Other.deb"] and j.spec["options"].get("fakesign")
              and not j.spec["options"].get("thin") and j.spec["options"].get("name") == "Renamed",
              "the job to save: two tweaks (one from the library), Fake-sign on, Thin off by hand, a name")
        await press(j, f"{tag}:p:o")
        check(btn("Save as preset") == f"{tag}:ps", "Options has the Save as preset button")
        clear()
        await press(j, f"{tag}:ps")
        check(any("Save as preset" in t for t in texts()), "Save as preset asks for a name")
        clear()
        await feed(msg(111, "x" * 30))
        check(not plist() and any("won't work" in t or "preset name" in t for t in texts())
              and app.session(111).awaiting == (j.id, "preset"), "a 30-character name is refused; the prompt stays")
        clear()
        await feed(msg(111, "Free Fire"))
        ff = by_name("Free Fire")
        check(ff is not None and ff["cmd"] == "freefire" and ff["items"] == ["d4d4d4"]
              and ff["options"].get("fakesign") is True and not ff["options"].get("thin")
              and "name" not in ff["options"] and "thin" in ff["touched"]
              and ff["bundles"] == ["com.example.one"] and presets().get("default") is None,
              f"saved: options (no per-app name), the library tweak, Thin set by hand, the app's bundle id ({ff})")
        check(any("Saved preset" in t and "Other.deb" in t and "Not saved" in t for t in texts()),
              "the saved notice names the add-on that is not in the library")
        check(app.session(111).awaiting is None, "the name prompt is closed after saving")
        raw = open(ppath, encoding="utf-8").read()
        check("FILEID-SECRET" not in raw, "the presets file holds no file id")
        if hasattr(os, "getuid"):
            check(os.stat(ppath).st_mode & 0o777 == 0o600, "the presets file is mode 0600")
        ffid = ff["id"]
        clear()
        await press(j, f"{tag}:p:s")
        names = [b.callback_data for b in all_buttons()]
        check(all(f"{tag}:{v}:{ffid}" in names for v in ("pa", "pd", "px", "pr"))
              and any("Free Fire" in t for t in texts()), "the presets view: apply, default, delete, rename")
        await cancel_all()

        # ----- another app, no default: nothing applied; apply by button -----
        j, tag = await new_job("PresetTwo", "com.example.two")
        check(not any("Applied" in t for t in texts()), "a preset for another app is not applied by itself")
        clear()
        await press(j, f"{tag}:pa:{ffid}")
        await settle()
        j.reload()
        check(j.spec.get("files") == ["Speed.dylib"] and j.spec["options"].get("fakesign")
              and not j.spec["options"].get("thin") and not app.session(111).pending,
              "apply: its options and its library tweak; Thin stays off (the preset's own choice)")
        check(any("Applied" in t and "Free Fire" in t for t in texts()), "apply shows the Applied notice")
        clear()
        await press(j, f"{tag}:pa:abcdef")
        check(answers() and answers()[-1] == (ui.PRESET_STALE_ALERT, True), "an unknown preset id: stale alert")
        await cancel_all()

        # ----- default: applied to every new .ipa -----
        j, tag = await new_job("PresetTwo", "com.example.two")
        await press(j, f"{tag}:pd:{ffid}")
        check(presets().get("default") == ffid and btn("★") == f"{tag}:pd:{ffid}", "the star button makes it the default")
        await cancel_all()
        j, tag = await new_job("PresetThree", "com.example.three")
        check(j.spec.get("files") == ["Speed.dylib"] and j.spec["options"].get("fakesign")
              and any("default preset" in t and "Free Fire" in t for t in texts()),
              "the default preset is applied to a new .ipa (with its library tweak)")

        # ----- a second preset remembered for this app wins over the default -----
        await press(j, f"{tag}:t:{code['fakesign']}:0")
        await press(j, f"{tag}:t:{code['enable_documents']}:1")
        await press(j, f"{tag}:ps")
        await feed(msg(111, "Docs"))
        docs = by_name("Docs")
        check(docs is not None and docs["cmd"] == "docs2" and docs["bundles"] == ["com.example.three"]
              and by_name("Free Fire")["bundles"] == ["com.example.one"],
              f"a second preset: its command avoids the /docs option ({docs and docs['cmd']})")
        await cancel_all()
        j, tag = await new_job("PresetThree", "com.example.three")
        check(j.spec["options"].get("enable_documents") and not j.spec["options"].get("fakesign")
              and any("your preset for this game" in t and "Docs" in t for t in texts()),
              "the preset remembered for this app wins over the default")
        await cancel_all()
        j, tag = await new_job("PresetOne", "com.example.one")
        check(j.spec["options"].get("fakesign") and any("your preset for this game" in t for t in texts()),
              "the first app gets its own preset")
        # saving the same name again replaces it, and remembers this app for it instead of the other
        await press(j, f"{tag}:ps")
        await feed(msg(111, "docs"))
        check(len(plist()) == 2 and by_name("docs") is not None and by_name("docs")["id"] == docs["id"]
              and sorted(by_name("docs")["bundles"]) == ["com.example.one", "com.example.three"]
              and by_name("Free Fire")["bundles"] == [], "the same name replaces that preset; one preset per app")
        await cancel_all()

        # ----- a reply command message carries its own setup: no auto-apply -----
        clear()
        await feed(msg(111, "/thin", reply_doc=reply_ipa("PresetFour", "com.example.four")))
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec["options"] == {"thin": True} and not q[0].spec.get("files"),
              "a reply command message gets no preset applied")
        await cancel_all()

        # ----- a preset command in a reply: its options and its library tweak, started at once -----
        clear()
        await feed(msg(111, "/freefire", reply_doc=reply_ipa("PresetFour", "com.example.four")))
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec.get("files") == ["Speed.dylib"] and q[0].spec["options"].get("fakesign")
              and not q[0].spec["options"].get("thin"),
              "reply /freefire: the preset's options and tweak, queued at once")
        await cancel_all()
        # named twice (directly and through the preset): fetched once, still started
        clear()
        await feed(msg(111, "/speed /freefire", reply_doc=reply_ipa("PresetFour", "com.example.four")))
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec.get("files") == ["Speed.dylib"], "a tweak named directly and by a preset: once")
        await cancel_all()
        clear()
        await feed(msg(111, "/library"))
        t = texts()
        check(t and "/freefire" in t[-1] and "/docs2" in t[-1] and ui.ulen(t[-1]) <= 4096,
              "/library lists the preset commands")

        # ----- rename a preset's command -----
        j, tag = await new_job("PresetFive", "com.example.five")
        await press(j, f"{tag}:p:s")
        await press(j, f"{tag}:pr:{ffid}")
        clear()
        await feed(msg(111, "/speed"))
        check(by_name("Free Fire")["cmd"] == "freefire" and any("already used" in t for t in texts()),
              "a preset command can't take a library item's name")
        await feed(msg(111, "/ff"))
        check(by_name("Free Fire")["cmd"] == "ff" and app.session(111).awaiting is None, "rename: /ff")
        await press(j, f"{tag}:p:b")
        await press(j, f"{tag}:lc:d4d4d4")
        await feed(msg(111, "ff"))
        lib = json.load(open(lpath, encoding="utf-8"))["items"]
        check(lib[0]["cmd"] == "speed", "a library command can't take a preset's name")
        await feed(msg(111, "/cancel"))

        # ----- a tweak sent while the .ipa arrives: the default preset goes under it, and its own
        # Thin-off (set by hand) wins over the Thin the tweak turned on by itself -----
        check(presets().get("default") == ffid, "Free Fire is still the default")
        slow = secret("slowipa")
        cached(slow, make_ipa("PresetSlow", "com.example.slow"))
        gate = gates[slow] = asyncio.Event()
        recache()
        up = asyncio.create_task(feed(msg(111, document=doc("PresetSlow.ipa", file_id=slow))))
        check(await wait_for(lambda: bool(staging())), "a slow .ipa opens a staging job (preset, tweak)")
        deb = secret("slowdeb")
        cached(deb, b"deb")
        await feed(msg(111, document=doc("Other.deb", file_id=deb)))
        j = staging()[0]
        check(j.spec["options"].get("thin") is True and "thin" not in (j.spec.get("touched") or []),
              "a tweak while receiving: Thin on by itself")
        gate.set()
        await up
        await settle()
        gates.pop(slow, None)
        j.reload()
        check(sorted(j.spec.get("files") or []) == ["Other.deb", "Speed.dylib"]
              and j.spec["options"].get("fakesign") and not j.spec["options"].get("thin")
              and "thin" in j.spec.get("touched", []) and any("default preset" in t for t in texts()),
              f"the default preset goes under the tweak; its Thin-off wins over the automatic Thin ({j.spec.get('options')})")
        await cancel_all()

        # ----- a command message while the .ipa arrives is the job's setup: no auto-apply -----
        # without /go: the panel never says the default was applied
        slow2 = secret("slowipa")
        cached(slow2, make_ipa("PresetSlow", "com.example.slow"))
        gate2 = gates[slow2] = asyncio.Event()
        recache()
        clear()
        up2 = asyncio.create_task(feed(msg(111, document=doc("PresetSlow.ipa", file_id=slow2))))
        check(await wait_for(lambda: bool(staging())), "a second slow .ipa opens a staging job (preset)")
        await feed(msg(111, "/fakesign /nowatch"))
        gate2.set()
        await up2
        await settle()
        gates.pop(slow2, None)
        js = staging()[0] if staging() else None
        check(js is not None and js.spec.get("ipa") and js.spec["options"] == {"fakesign": True, "no_watch": True}
              and not js.spec.get("files") and not any("default preset" in t for t in texts()),
              "a command message (no /go) while the .ipa arrives: no default preset applied")
        if js is not None:
            await feed(msg(111, "/cancel"))

        # with /go: it starts with only what was named
        slow = secret("slowipa")
        cached(slow, make_ipa("PresetSlow", "com.example.slow"))
        gate = gates[slow] = asyncio.Event()
        recache()
        up = asyncio.create_task(feed(msg(111, document=doc("PresetSlow.ipa", file_id=slow))))
        check(await wait_for(lambda: bool(staging())), "a slow .ipa opens a staging job (preset)")
        clear()
        go = asyncio.create_task(feed(msg(111, "/thin /go")))
        check(await wait_for(lambda: any("as soon as everything has arrived" in x for x in texts())),
              "/thin /go while the .ipa arrives: waits")
        gate.set()
        await up
        await go
        await settle()
        gates.pop(slow, None)
        q = mine(jq.QUEUED)
        check(len(q) == 1 and q[0].spec["options"] == {"thin": True} and "thin" in q[0].spec.get("touched", [])
              and not q[0].spec.get("files") and not any("default preset" in t for t in texts()),
              f"a command message while the .ipa arrives: no default preset on top ({q and q[0].spec.get('options')})")
        # ----- Patch again carries its own setup: no preset applied -----
        jq_ = q[0] if q else None
        data = presets()
        data["presets"].append({"id": "f0f0f0", "name": "Opts", "cmd": "opts",
                                "options": {"enable_documents": True}, "touched": [], "items": [], "bundles": []})
        data["default"] = "f0f0f0"
        with open(ppath, "w", encoding="utf-8") as f:
            json.dump(data, f)
        if jq_ is not None:
            with open(jq_.p("out", "patched.ipa"), "wb") as f:
                f.write(b"patched")
            jq_.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                           finished=time.time(), reason="ok")
            check(await wait_gone(jq_.path, tries=200), "the preset job is delivered")
            cached(slow, make_ipa("PresetSlow", "com.example.slow"))
            recache()
            clear()
            await feed(cb(111, f"{ui.tag_of(jq_.id)}:ra", 7))
            await settle()
            jj = staging()[0] if staging() else None
            check(jj is not None and jj.spec.get("ipa") and not jj.spec["options"].get("enable_documents")
                  and jj.spec["options"].get("thin") and not any("Applied" in t for t in texts()),
                  "Patch again: the recipe's setup, no preset applied")
        await cancel_all()
        # ----- reply to start with a tweak: the default preset is applied to the new job -----
        clear()
        oth = secret("other2")
        cached(oth, b"deb")
        await feed(msg(111, document=doc("Other.deb", file_id=oth),
                       reply_doc=reply_ipa("PresetSeven", "com.example.seven")))
        await settle()
        j = staging()[0] if staging() else None
        check(j is not None and j.spec.get("files") == ["Other.deb"] and j.spec["options"].get("enable_documents")
              and j.spec["options"].get("thin") and any("default preset" in t and "Opts" in t for t in texts()),
              "reply to start: the default preset is applied, Thin on for the tweak")
        # ----- applying an options-only preset to a job with a tweak keeps Thin on -----
        await press(j, f"{ui.tag_of(j.id)}:t:{code['enable_documents']}:0")
        await press(j, f"{ui.tag_of(j.id)}:pa:f0f0f0")
        check(j.spec["options"].get("thin") is True and j.spec["options"].get("enable_documents"),
              "apply by button: a job with a tweak keeps Thin on")
        # ----- a preset command gives the preset's own Thin-off, as its apply button does -----
        check("thin" not in (j.spec.get("touched") or []), "Thin is on only because of the tweak")
        clear()
        await feed(msg(111, "/ff"))
        await settle()
        j.reload()
        check(not j.spec["options"].get("thin") and "thin" in j.spec.get("touched", [])
              and j.spec["options"].get("fakesign") and "Speed.dylib" in (j.spec.get("files") or []),
              f"/ff on a job with a tweak: the preset's Thin-off wins ({j.spec.get('options')})")
        await cancel_all()
        data = presets()
        data["presets"] = [x for x in data["presets"] if x["id"] != "f0f0f0"]
        data["default"] = ffid
        with open(ppath, "w", encoding="utf-8") as f:
            json.dump(data, f)

        # ----- delete: the default goes with it -----
        j, tag = await new_job("PresetFive", "com.example.five")
        await press(j, f"{tag}:px:{ffid}")
        check(by_name("Free Fire") is None and presets().get("default") is None and len(plist()) == 1,
              "delete removes the preset and clears the default")

        # ----- a preset whose library item is gone: named, dropped from the preset -----
        data = presets()
        data["presets"][0]["items"].append("eeeeee")
        data["presets"][0]["labels"]["eeeeee"] = "Gone.deb"
        with open(ppath, "w", encoding="utf-8") as f:
            json.dump(data, f)
        clear()
        await press(j, f"{tag}:pa:{docs['id']}")
        check(any("Gone.deb" in t and "Couldn't add" in t for t in texts()) and "eeeeee" not in by_name("docs")["items"],
              "a library item that is gone: named on apply and dropped from the preset")
        await cancel_all()

        # ----- the app card says when the app already carries injected items -----
        j, tag = await new_job("Patched", "com.example.six",
                               extra=("Frameworks/iGameGod.framework/iGameGod", "Frameworks/Hack.dylib"))
        check(j.spec["info"].get("known") == ["iGameGod"] and j.spec["info"].get("loose_dylibs") == 1
              and any("Already contains" in t and "iGameGod" in t for t in texts()),
              "an already-patched app: the card says what it contains")
        await cancel_all()

        # ----- checks after patching: shown on the Done panel and in the caption -----
        jw = jq.create(JOBS, 111, 111)
        jw.spec["panel"] = 9400
        jw.save_spec()
        with open(jw.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        clear()
        jw.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                      finished=time.time(), reason="ok",
                      warnings=[{"code": "missing_dep", "name": "Hack.dylib", "detail": "@rpath/Lib.dylib"},
                                {"code": "arm64e", "name": "Other.dylib", "detail": ""}])
        app.track(jw.id)
        check(await wait_gone(jw.path, tries=200), "a done job with warnings is delivered")
        sd = of_type(SendDocument)
        check(any("2 checks to look at" in t and "Hack.dylib" in t for t in texts())
              and sd and "check" in (sd[-1].caption or ""), "the checks are shown on Done and in the caption")
        jc = jq.create(JOBS, 111, 111)
        with open(jc.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        clear()
        jc.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                      finished=time.time(), reason="ok")
        app.track(jc.id)
        check(await wait_gone(jc.path, tries=200) and not any("to look at" in t for t in texts()),
              "no warnings: nothing extra on Done")

        # ----- the janitor never sweeps the presets -----
        old = time.time() - 90 * 86400
        for path in (ppath, pdir):
            os.utime(path, (old, old))
        janitor.sweep_jobs(JOBS, app.cfg.job_ttl, app.cfg.job_timeout)
        check(os.path.isfile(ppath), "the janitor leaves .presets alone")

        clear()
        out = " ".join(shown)
        check(not any(v in out for v in seen) and "FILEID-SECRET" not in out,
              "presets: no file id in any panel text, reply or button")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check("FILEID-SECRET" not in out and "file_id" not in out,
          f"presets: no file id in the logs ({len(out.splitlines())} log lines captured)")


async def access_checks(check):
    """Roles, access modes, the control panel, features and limits, broadcast (a separate App
    with its own jobs and state folders; the clock of its store is injected)."""
    import dataclasses
    import logging
    from aiogram.exceptions import TelegramForbiddenError
    from bot import access, admin, admin_ui
    OWNER, ADM, MGR, USR, G1, G2, G3, G4 = 111, 2001, 2002, 2003, 2004, 2005, 2006, 2007
    NAME = "Zed-NAME-SENTINEL"
    jobs2, state2 = os.path.join(TMP, "jobs2"), os.path.join(TMP, "state2")
    os.makedirs(jobs2)
    cfg = dataclasses.replace(Config.from_env(), jobs_dir=jobs2, state_dir=state2)
    a = App(cfg)
    a.bot.session = FakeSession()
    a.poll = 0.05
    a.min_edit = 0.0
    a.admin.rate = 0.0
    clock = [time.time()]
    a.store.now = lambda: clock[0]
    feed = lambda u: a.dp.feed_update(a.bot, u)  # noqa: E731
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    CHAN = -1007770001

    def to(uid):
        return [c for c in calls if isinstance(c, (SendMessage, EditMessageText)) and c.chat_id == uid]

    def said(uid, text):
        return any(text in (c.text or "") for c in to(uid))

    def alerts(uid=None):
        return [a_.text or "" for a_ in of_type(AnswerCallbackQuery) if a_.show_alert]

    def kb_data(uid, text):
        for c in reversed(to(uid)):
            if c.reply_markup is not None:
                for row in c.reply_markup.inline_keyboard:
                    for b in row:
                        if text in b.text:
                            return b.callback_data
        return None

    def getfiles():
        return len(of_type(GetFile))

    def mine(uid, state=None):
        return [j for j in jq.all_jobs(jobs2) if j.spec.get("user_id") == uid and (state is None or j.state == state)]

    async def m(uid, text=None, **kw):
        await feed(msg(uid, text, first=NAME, username=f"user_{uid}", **kw))

    async def press(uid, data, mid=None):
        await feed(cb(uid, data, message_id=mid or a.admin.panels.get(uid, 5), first=NAME))

    async def upload_ipa(uid, size=1000, name="App.ipa"):
        fid = f"FILEID-SECRET-ipa-{uid}-{os.urandom(3).hex()}"
        cached(fid, make_ipa("Acc", "com.example.acc"))
        await m(uid, document=doc(name, size=size, file_id=fid))
        await wait_for(lambda: not a.tasks, tries=200)
        st = mine(uid, jq.STAGING)
        return st[0] if st else None

    async def start(uid, job):
        calls.clear()
        await press(uid, f"{ui.tag_of(job.id)}:go", job.spec.get("panel") or 5)
        job.reload()
        return job.state

    try:
        # ----- defaults: owners only; a stranger gets nothing and causes no download -----
        calls.clear()
        cached("strangerfile", make_ipa())
        await m(G1, "/start")
        await m(G1, document=doc("S.ipa", file_id="strangerfile"))
        await press(G1, "adm:h")
        await press(G1, "adm:ur:2004:a")
        await press(G1, "acc:ok")
        check(calls == [] and getfiles() == 0, "defaults: a stranger gets no reply and nothing is downloaded")
        check(a.store.role_of(G1) == access.GUEST and G1 in a.store.users,
              "defaults: the stranger is in the registry as a guest")

        # ----- the owner's panel; roles by button and by prompt -----
        calls.clear()
        await m(OWNER, "/admin")
        check(said(OWNER, "Control panel") and OWNER in a.admin.panels, "/admin opens the owner's panel")
        await press(OWNER, f"adm:ur:{ADM}:a")
        await press(OWNER, f"adm:ur:{MGR}:m")
        await press(OWNER, "adm:ua")
        await m(OWNER, str(USR))
        check(a.store.role_of(ADM) == "admin" and a.store.role_of(MGR) == "manager"
              and a.store.role_of(USR) == "user", "owner sets admin, manager and (by prompt) user")
        check(any(c.scope.chat_id == ADM and "admin" in [x.command for x in c.commands]
                  for c in of_type(SetMyCommands)), "a new admin gets the menu with /admin")
        for uid in (ADM, MGR, USR):
            await m(uid, "/start")  # seen: a name in the registry

        # ----- hierarchy: owners untouchable, nobody acts at or above their level, nor on themselves -----
        calls.clear()
        await m(ADM, "/admin")
        await m(MGR, "/admin")
        check(said(ADM, "Control panel") and said(MGR, "Control panel"), "admin and manager open their panels")
        check(not kb_data(MGR, "Access") and kb_data(ADM, "Access"), "a manager's panel has no Access section")
        calls.clear()
        for data in (f"adm:ur:{OWNER}:n", f"adm:ub:{OWNER}:1", f"adm:ur:{ADM}:n", f"adm:ur:{ADM}:u",
                     f"adm:ur:{MGR}:a"):
            await press(ADM, data)
        await press(MGR, f"adm:ur:{ADM}:n")
        await press(MGR, f"adm:ur:{USR}:m")
        await press(MGR, f"adm:ub:{ADM}:1")
        check(a.store.role_of(OWNER) == "owner" and a.store.role_of(ADM) == "admin"
              and a.store.role_of(MGR) == "manager" and a.store.role_of(USR) == "user"
              and not a.store.is_banned(ADM), "hierarchy: every crafted press on owners, equals or above is refused")
        check(len(alerts()) == 8, f"hierarchy: each refusal answers with an alert ({len(alerts())})")
        await press(ADM, f"adm:ur:{MGR}:u")
        check(a.store.role_of(MGR) == "user", "an admin can demote a manager")
        await press(OWNER, f"adm:ur:{MGR}:m")

        # ----- a demoted admin's old buttons are refused; a removed manager loses the panel -----
        await press(OWNER, f"adm:ur:{ADM}:m")
        calls.clear()
        await press(ADM, "adm:v:acc")
        check(any("no longer have access" in t for t in alerts()) and a.store.settings["access"]["guests"] == "none",
              "a demoted admin's Access button is refused (role re-read on each press)")
        await press(ADM, "adm:gm:o")
        check(a.store.settings["access"]["guests"] == "none", "a demoted admin can't change settings")
        await press(OWNER, f"adm:ur:{ADM}:a")
        await press(OWNER, f"adm:ur:{MGR}:n")
        calls.clear()
        await press(MGR, "adm:h")
        check(any("no longer have access" in t for t in alerts())
              and any(isinstance(c, EditMessageReplyMarkup) and c.chat_id == MGR for c in calls),
              "a former manager's panel press: alert, and the buttons are removed")
        calls.clear()
        await press(MGR, "adm:h")
        check(not alerts() and [type(c) for c in calls] == [AnswerCallbackQuery]
              and not of_type(AnswerCallbackQuery)[0].text,
              "after that, their presses get only an empty answer (no spinner, no second alert)")
        # After a restart (the in-memory panels are gone) the audit log still knows they were staff.
        a.admin.panels.clear()
        a.admin.alerted.clear()
        a.admin.roles_seen = None
        calls.clear()
        await press(MGR, "adm:h", 77)
        check(any("no longer have access" in t for t in alerts())
              and any(isinstance(c, EditMessageReplyMarkup) and c.chat_id == MGR for c in calls),
              "after a restart a former manager's old panel press still gets the alert and loses its buttons")
        calls.clear()
        await press(G2, "adm:h", 78)
        await press(G2, f"adm:uc:{G2}", 78)
        check(calls == [], "someone who was never staff still gets nothing for a crafted panel press")
        await press(OWNER, f"adm:ur:{MGR}:m")

        # ----- open: terms first (non-staff only), then the user's own limits -----
        await press(OWNER, "adm:gm:o")
        check(a.store.settings["access"]["guests"] == "open", "owner opens the bot to everyone")
        calls.clear()
        await m(G1, "/start")
        check(said(G1, "Before you start") and kb_data(G1, "I agree") == "acc:ok",
              "open: a guest's /start shows the rights notice with I agree")
        await m(G1, document=doc("S.ipa", file_id="strangerfile"))
        check(getfiles() == 0 and len(to(G1)) == 1, "open: an upload before I agree downloads nothing (no repeat reply)")
        calls.clear()
        await press(G1, "acc:ok")
        check(a.store.entry(G1).get("terms") is True, "I agree is stored")
        check(said(G1, "Your limits") and said(G1, "per day"),
              "I agree: the welcome with the guest's own limits follows at once")
        calls.clear()
        await press(G1, "acc:ok")
        check(not said(G1, "Your limits"), "I agree pressed again: no second welcome")
        calls.clear()
        await m(G1, "/start")
        check(said(G1, "Your limits") and said(G1, "per day"), "open: the welcome shows the guest's own limits")
        calls.clear()
        await m(ADM, "/start")
        check(not said(ADM, "Before you start") and not said(ADM, "Your limits"), "staff never see the notice")
        j = await upload_ipa(G1)
        check(j is not None and getfiles() == 1, "open: after I agree a guest's .ipa opens a job")
        if j is not None:
            j.delete()
            a.sessions.pop(G1, None)

        # ----- members mode, without and with a channel -----
        await press(OWNER, "adm:gm:m")
        await press(OWNER, "adm:h")
        check(any("no channel is set" in t for t in texts(to(OWNER))), "members mode with no channel: a panel warning")
        calls.clear()
        await m(G2, "/start")
        check(not to(G2), "members mode with no channel: closed (silent)")
        chats[CHAN] = {"id": CHAN, "type": "channel", "title": "Chan", "username": "acc_chan"}
        members[(CHAN, BOT_ID)] = "administrator"
        await press(OWNER, "adm:v:ch")
        await press(OWNER, "adm:ca")
        await m(OWNER, "@acc_chan")
        chans = a.store.channels()
        check(len(chans) == 1 and chans[0]["id"] == CHAN and chans[0]["link"] == "https://t.me/acc_chan",
              "a channel is added from its @username, with its link")
        chats[CHAN - 1] = {"id": CHAN - 1, "type": "channel", "title": "NoAdmin"}
        await press(OWNER, "adm:ca")
        await m(OWNER, document=None, text="x", forward={"type": "channel", "date": int(time.time()),
                                                          "chat": {"id": CHAN - 1, "type": "channel", "title": "N"},
                                                          "message_id": 1})
        check(len(a.store.channels()) == 1 and any("not an admin" in t for t in texts(to(OWNER))),
              "a forwarded post from a channel where the bot isn't admin is refused")
        await press(OWNER, "adm:pc")
        calls.clear()
        await m(G2, "/start")
        check(said(G2, "Join first") and kb_data(G2, "I joined") == "acc:jn", "members: a non-member gets Join first")
        n_gcm = len(of_type(GetChatMember))
        members[(CHAN, G2)] = "member"
        await press(G2, "acc:jn")
        check(said(G2, "Before you start"), "I joined: re-checked at once, then the rights notice")
        await press(G2, "acc:jn")
        check(any("tap again" in t for t in alerts()), "I joined twice within 5 s: wait")
        await press(G2, "acc:ok")
        before = len(of_type(GetChatMember))
        members[(CHAN, G2)] = "left"
        calls.clear()
        await m(G2, "/start")
        check(said(G2, "Your limits") and len(of_type(GetChatMember)) == 0 and before > n_gcm,
              "membership 'yes' is cached (left a moment ago: still in for 10 min)")
        a.admin.member_cache.clear()
        calls.clear()
        await m(G2, "/start")
        check(said(G2, "Join first"), "after the cache, a member who left is asked to join again")

        def lookups(uid):
            return len([c for c in of_type(GetChatMember) if c.user_id == uid])
        calls.clear()
        await m(G2, "/start")
        await m(G2, "/start")
        check(lookups(G2) == 0 and said(G2, "Join first"), "membership 'no' is cached too (no lookup within 60 s)")
        ok_until = a.admin.member_cache[G2][1]
        check(55 <= ok_until - time.monotonic() <= 60, "the 'no' is kept for 60 s, not 10 min")
        a.admin.member_cache[G2] = (False, time.monotonic() - 1)  # 60 s later
        calls.clear()
        await m(G2, "/start")
        check(lookups(G2) == len(a.store.channels()) == 1, "after 60 s a 'no' is looked up again (once per channel)")
        for st, want in (("member", True), ("creator", True), ("administrator", True), ("restricted", True),
                         ("restricted_out", False), ("left", False), ("kicked", False),
                         (TelegramBadRequest(method=GetMe(), message="Bad Request: user not found"), False)):
            members[(CHAN, G3)] = st
            got = await a.admin.is_member(G3, force=True)
            check(got is want, f"membership status {st if isinstance(st, str) else 'error'}: {want}")
        members.pop((CHAN, G3), None)

        # ----- request mode -----
        await press(OWNER, "adm:gm:r")
        a.store.users.get(G3, {}).pop("terms", None)
        calls.clear()
        await m(G3, "/start")
        check(said(G3, "Ask for access") and kb_data(G3, "Ask for access") == "acc:rq", "request: /start offers the request")
        await press(G3, "acc:rq")
        req_msgs = [c for c in calls if isinstance(c, SendMessage) and "Access request" in (c.text or "")]
        check(a.store.entry(G3).get("req") and {c.chat_id for c in req_msgs} >= {OWNER, ADM},
              "a request is stored and sent to staff with the users permission")
        check(all(NAME in c.text and len(c.text) < 4096 for c in req_msgs), "the request names the person (escaped)")
        calls.clear()
        await press(G3, "acc:rq")
        await m(G3, "/start")
        check(said(G3, "waiting"), "a pending request: /start says it is waiting")
        owner_notice = next((sent_ids.get(id(c)) for c in req_msgs if c.chat_id == OWNER), None)
        calls.clear()
        await press(OWNER, f"adm:uc:{G3}", owner_notice)
        card_panel = a.admin.panels.get(OWNER)
        check(card_panel is not None and card_panel != owner_notice
              and any(isinstance(c, SendMessage) and c.chat_id == OWNER and NAME in (c.text or "") for c in calls)
              and not any(isinstance(c, EditMessageText) and c.message_id == owner_notice for c in calls),
              "Card on a request notice opens the card as a new panel; the notice is left alone")
        check((kb_data(OWNER, "Back") or "").startswith("adm:rl:"),
              "the card opened from a request notice goes Back to Requests")
        calls.clear()
        await press(OWNER, f"adm:ra:{G3}", owner_notice)
        check(a.store.role_of(G3) == "user" and said(G3, "got access")
              and any("Approved" in t for t in texts(to(ADM))), "approve: role user, they're told, the notices say so")
        check(a.admin.panels.get(OWNER) == card_panel
              and any(isinstance(c, EditMessageText) and c.message_id == owner_notice and "Approved" in (c.text or "")
                      for c in calls)
              and not any(isinstance(c, EditMessageText) and c.message_id == card_panel for c in calls),
              "answering the request edits the notice, never the panel opened from it")
        await m(G4, "/start")
        await press(G4, "acc:rq")
        calls.clear()
        await press(ADM, "adm:v:rq")
        await press(ADM, f"adm:rd:{G4}")
        check(not a.store.entry(G4).get("req") and not to(G4), "deny (silent): cleared, no message to them")
        calls.clear()
        await press(G4, "acc:rq")
        check(any("already asked" in t for t in alerts()) and not a.store.entry(G4).get("req"),
              "asking again within 24 h is refused")
        clock[0] += 86400 + 60
        await press(G4, "acc:rq")
        check(a.store.entry(G4).get("req"), "after 24 h they may ask again")
        await press(ADM, f"adm:rb:{G4}")
        check(a.store.is_banned(G4), "deny and ban")
        calls.clear()
        await m(G4, "/start")
        await press(G4, "acc:rq")
        check(calls == [], "a banned user gets nothing at all")

        # ----- maintenance -----
        a.store.users[USR]["terms"] = True
        ju = await upload_ipa(USR)
        check(ju is not None, "a user opens a job")
        queued = jq.create(jobs2, 3999, 3999)
        queued.set_status(jq.QUEUED)
        await press(OWNER, "adm:mo:1")
        check(a.store.settings["maintenance"]["on"], "maintenance on")
        calls.clear()
        n0 = getfiles()
        await m(USR, document=doc("x.dylib", file_id="strangerfile"))
        await m(USR, "/start")
        check(getfiles() == n0 and said(USR, "Maintenance"), "maintenance: a user's upload is refused, /start says why")
        queued.reload()
        check(queued.state == jq.QUEUED and not queued.cancel_requested(), "maintenance: queued and running jobs are left alone")
        queued.delete()
        if ju is not None:  # the job was set up before: its Start is refused at queue time
            ju.spec["panel"] = 5
            ju.save_spec()
            st_ = a.store.settings["maintenance"]
            a.store.settings["maintenance"] = dict(st_, on=True)
            # the middleware refuses the press itself; check the queue-time gate directly
            note = a.queue_refusal(USR, ju, False, a.lim(USR))
            check(note is not None and "Maintenance" in note[0], "maintenance: the queue-time check refuses a user's Start")
        ja = await upload_ipa(ADM)
        check(ja is not None, "maintenance: staff still upload")
        if ja is not None:
            check(await start(ADM, ja) == jq.QUEUED and ja.spec.get("priority") == 0,
                  "maintenance: staff still start (priority 0)")
            ja.delete()
        await press(OWNER, "adm:mo:0")

        # ----- features: each path refuses what the user's audience excludes; owners always -----
        for code in ("tweaks", "basic", "library", "presets", "again", "commands", "edits"):
            await press(OWNER, f"adm:fc:{code}:o")
        check(all(a.store.settings["features"][c] == "owners"
                  for c in ("tweaks", "basic", "library", "presets", "again", "commands")), "features set to owners only")
        ju = mine(USR, jq.STAGING)[0] if mine(USR, jq.STAGING) else await upload_ipa(USR)
        tag = ui.tag_of(ju.id)
        calls.clear()
        n0 = getfiles()
        await m(USR, document=doc("t.deb", file_id="strangerfile"))
        check(getfiles() == n0 and any("Not available to you" in t for t in texts(to(USR))),
              "feature: a tweak upload is refused before any download")
        calls.clear()
        await press(USR, f"{tag}:t:s:1", ju.spec.get("panel"))
        ju.reload()
        check(not ju.spec["options"].get("fakesign") and any("Not available" in t for t in alerts()),
              "feature: an option button is refused")
        for data in (f"{tag}:p:b", f"{tag}:p:s", f"{tag}:v:n", f"{tag}:rb"):
            calls.clear()
            await press(USR, data, ju.spec.get("panel"))
            check(any("Not available" in t for t in alerts()), f"feature: {data.split(':', 1)[1]} is refused")
        calls.clear()
        await m(USR, "/thin /fakesign")
        ju.reload()
        check(not ju.spec["options"] and any("Not available" in t for t in texts(to(USR))),
              "feature: a command message is refused")
        os.makedirs(os.path.join(jobs2, ".presets"), exist_ok=True)
        with open(os.path.join(jobs2, ".presets", f"{USR}.json"), "w", encoding="utf-8") as f:
            json.dump({"user_id": USR, "default": None, "presets": [
                {"id": "abcdef", "name": "P", "cmd": "pp", "options": {"fakesign": True}, "touched": [],
                 "items": [], "bundles": []}]}, f)
        calls.clear()
        await press(USR, f"{tag}:pa:abcdef", ju.spec.get("panel"))
        ju.reload()
        check(not ju.spec["options"].get("fakesign") and any("Not available" in t for t in alerts()),
              "feature: a preset apply is refused")
        ju.spec["options"] = {"fakesign": True}  # set up before the feature went away
        ju.save_spec()
        await press(OWNER, "adm:fc:edits:e")
        check(await start(USR, ju) == jq.STAGING and any("Not available" in t for t in alerts()),
              "feature: Start refuses a job using a feature the user lost")
        ju.spec["options"] = {}
        ju.save_spec()
        os.makedirs(os.path.join(jobs2, ".recipes"), exist_ok=True)
        rid = jq.new_job_id()
        with open(os.path.join(jobs2, ".recipes", f"{USR}.json"), "w", encoding="utf-8") as f:
            json.dump({"user_id": USR, "job_id": rid, "saved": time.time(),
                       "ipa": {"file_id": "FILEID-SECRET-r", "name": "a.ipa", "size": 1},
                       "options": {}, "touched": [], "items": []}, f)
        calls.clear()
        await press(USR, f"{ui.tag_of(rid)}:ra")
        check(any("Not available" in t for t in alerts()) and mine(USR, jq.STAGING)[0].id == ju.id,
              "feature: Patch again is refused")
        # every other feature, one path each (switched off one at a time)
        with open(os.path.join(jobs2, ".library", f"{USR}.json") if os.path.isdir(os.path.join(jobs2, ".library"))
                  else (os.makedirs(os.path.join(jobs2, ".library")) or os.path.join(jobs2, ".library", f"{USR}.json")),
                  "w", encoding="utf-8") as f:
            json.dump({"user_id": USR, "items": [{"id": "a1b2c3", "name": "L.deb", "stored_name": "L.deb",
                                                  "kind": "files", "size": 10, "file_id": "FILEID-SECRET-lib",
                                                  "saved_at": time.time(), "cmd": "ll"}]}, f)
        for code in ("tweaks", "basic", "library", "presets", "again", "commands"):
            await press(OWNER, f"adm:fc:{code}:e")
        cached("cy", b"PK")
        cached("pl2", plistlib.dumps({"A": 1}))
        table = (("icon", "press", f"{tag}:u:k"), ("plists", "press", f"{tag}:u:l"),
                 ("plists", "upload", doc("x.plist", file_id="pl2")), ("advanced", "press", f"{tag}:c:9"),
                 ("advanced", "press", f"{tag}:t:i:1"), ("game", "press", f"{tag}:t:gm:1"),
                 ("library", "press", f"{tag}:lb:a1b2c3"), ("tweaks", "press", f"{tag}:lb:a1b2c3"),
                 ("icon", "upload", doc("z.cyan", file_id="cy")), ("tweaks", "upload", doc("z.cyan", file_id="cy")))
        for code, how, what in table:
            await press(OWNER, f"adm:fc:{code}:o")
            before = json.dumps(mine(USR, jq.STAGING)[0].spec, sort_keys=True)
            calls.clear()
            if how == "press":
                await press(USR, what, ju.spec.get("panel"))
                refused_ = any("Not available" in t for t in alerts() + texts(to(USR)))
            else:
                await m(USR, document=what)
                refused_ = any("Not available" in t for t in texts(to(USR))) and getfiles() == 0
            await wait_for(lambda: not a.tasks, tries=100)
            after = json.dumps(mine(USR, jq.STAGING)[0].spec, sort_keys=True)
            check(refused_ and before == after and getfiles() == 0,
                  f"feature {code} off: {how} {what if isinstance(what, str) else what['file_name']} is refused")
            await press(OWNER, f"adm:fc:{code}:e")
        # the 'apps at a time' cap: a second .ipa does not replace the job being set up
        calls.clear()
        await m(USR, document=doc("Second.ipa", file_id="strangerfile"))
        check(getfiles() == 0 and mine(USR, jq.STAGING)[0].id == ju.id
              and any("at a time" in t for t in texts(to(USR))), "staging cap: a second .ipa is refused, nothing fetched")
        # a limit above 1 still behaves as 1 (one setup per user): the setup is kept, not replaced
        for tier in ("user", "guest"):
            a.store.settings["limits"][tier]["staging"] = 3
        calls.clear()
        await m(USR, document=doc("Third.ipa", file_id="strangerfile3"))
        check(getfiles() == 0 and len(mine(USR, jq.STAGING)) == 1 and mine(USR, jq.STAGING)[0].id == ju.id
              and any("at a time" in t for t in texts(to(USR))),
              "staging cap set to 3: a second .ipa is still refused, the setup is not replaced")
        for tier in ("user", "guest"):
            a.store.settings["limits"][tier]["staging"] = 1
        for code in access.FEATURE_CODES:  # every feature for owners only: the owner still has them all
            await press(OWNER, f"adm:fc:{code}:o")
        check(all(v == "owners" for v in a.store.settings["features"].values())
              and a.refused_features(USR, ("tweaks",)) is not None, "every feature set to owners only")
        jo = await upload_ipa(OWNER)
        cached("ownerdeb", b"!<arch>\n")
        await m(OWNER, document=doc("o.deb", file_id="ownerdeb"))
        jo.reload()
        check(jo is not None and jo.spec.get("files") == ["o.deb"], "owners keep every feature (all set to owners)")
        jo.delete()
        a.sessions.pop(OWNER, None)
        for code in access.FEATURE_CODES:
            await press(OWNER, f"adm:fc:{code}:e")

        # ----- per-tier limits -----
        await press(OWNER, "adm:lm:uup:1")
        await press(OWNER, "adm:lm:uad:1")
        await press(OWNER, "adm:lm:udj:1")
        await press(OWNER, "adm:lm:q:1")
        lim = a.lim(USR)
        check(lim.upload == 1024 * 1024 and lim.addons == 1 and lim.daily == 1 and lim.queue == 1,
              f"limits set from the panel ({lim})")
        calls.clear()
        n0 = getfiles()
        await m(USR, document=doc("Big.ipa", size=2 * 1024 * 1024, file_id="strangerfile"))
        check(getfiles() == n0 and any("Too big" in t for t in texts(to(USR))),
              "upload cap: refused before any download")
        cached("d1", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        cached("d2", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        await m(USR, document=doc("one.dylib", file_id="d1"))
        n0 = getfiles()
        await m(USR, document=doc("two.dylib", file_id="d2"))
        ju.reload()
        check(ju.spec.get("files") == ["one.dylib"] and getfiles() == n0, "add-on cap: the second add-on is refused")
        with open(ju.p("in", "app.ipa"), "ab") as f:  # bigger than the user's limit (an unknown size)
            f.write(b"\0" * (1024 * 1024 + 1))
        check(await start(USR, ju) == jq.STAGING and any("over your upload limit" in t for t in alerts()),
              "queue time: a file over the user's upload limit is refused")
        with open(ju.p("in", "app.ipa"), "wb") as f:
            f.write(make_ipa("Acc", "com.example.acc"))
        with open(os.path.join(jobs2, ".recipes", f"{USR}.json"), "w", encoding="utf-8") as f:
            json.dump({"user_id": USR, "job_id": rid, "saved": time.time(),
                       "ipa": {"file_id": "FILEID-SECRET-r", "name": "a.ipa", "size": 1}, "options": {},
                       "touched": [], "items": [{"kind": "files", "name": f"r{i}.dylib",
                                                 "file_id": f"FILEID-SECRET-r{i}"} for i in range(2)]}, f)
        calls.clear()
        await press(USR, f"{ui.tag_of(rid)}:ra")
        check(any("add-ons per job" in t for t in alerts()) and getfiles() == 0,
              "Patch again over the user's add-on limit is refused before any download")
        other = jq.create(jobs2, 3998, 3998)
        other.set_status(jq.QUEUED)
        check(await start(USR, ju) == jq.STAGING and any("queue is full" in t.lower() for t in alerts()),
              "queue cap: a user's Start is refused at the panel's queue limit")
        js = await upload_ipa(ADM)
        check(await start(ADM, js) == jq.QUEUED, "queue cap: staff use the server's limit")
        check(jq.queue_position(jobs2, js.id) == 1 and jq.next_queued(jobs2).id == js.id,
              "staff job first in the queue (priority)")
        for j_ in (other, js):
            j_.delete()
        check(await start(USR, ju) == jq.QUEUED and ju.spec.get("priority") == 1
              and a.store.jobs_today(USR) == 1, "a user's job is queued with priority 1 and counted")
        ju.delete()
        ju = await upload_ipa(USR)
        check(await start(USR, ju) == jq.STAGING and any("Daily limit" in t for t in alerts()),
              "daily cap: the second job today is refused")
        clock[0] += 86400
        check(await start(USR, ju) == jq.QUEUED, "daily cap: resets at the next UTC day")
        # stats: a finished job is counted once
        with open(ju.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        ju.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 2,
                      finished=time.time(), reason="ok")
        a.track(ju.id)
        await wait_for(lambda: not os.path.exists(ju.path), tries=200)
        today = a.store.stats.get(access.utc_day(clock[0])) or {}
        check(today.get("jobs") == 1 and today.get("ok") == 1, f"stats: the finished job is counted once ({today})")
        await press(OWNER, "adm:v:st")
        check(any("Stats" in t for t in texts(to(OWNER))), "the stats view renders")

        # ----- Patch again: every add-on's size against the user's own upload limit -----
        check(not mine(USR, jq.STAGING) and not mine(USR, jq.QUEUED), "USR has no job now")
        await press(OWNER, "adm:lm:uup:2")

        def recipe(job_id, items, ipa_fid="FILEID-SECRET-rg", ipa_size=1000):
            with open(os.path.join(jobs2, ".recipes", f"{USR}.json"), "w", encoding="utf-8") as f:
                json.dump({"user_id": USR, "job_id": job_id, "saved": time.time(),
                           "ipa": {"file_id": ipa_fid, "name": "a.ipa", "size": ipa_size}, "options": {},
                           "touched": [], "items": items}, f)
        rid3 = jq.new_job_id()
        for items, what in (([{"kind": "files", "name": "big.dylib", "file_id": "FILEID-SECRET-rbig",
                               "size": 3 * 1024 * 1024}], "over the limit"),
                            ([{"kind": "files", "name": "big.dylib", "file_id": "FILEID-SECRET-rbig"}],
                             "of unknown size")):
            recipe(rid3, items)
            calls.clear()
            await press(USR, f"{ui.tag_of(rid3)}:ra")
            await wait_for(lambda: not a.tasks, tries=100)
            check(any("over your upload limit" in t for t in alerts()) and getfiles() == 0
                  and not mine(USR, jq.STAGING), f"Patch again with an add-on {what}: refused before any download")
        cached("FILEID-SECRET-rg", make_ipa("Acc", "com.example.acc"))
        cached("FILEID-SECRET-rbig", b"\xcf\xfa\xed\xfe" + b"\0" * 60)
        recipe(rid3, [{"kind": "files", "name": "big.dylib", "file_id": "FILEID-SECRET-rbig",
                       "size": 1536 * 1024}])
        gates["FILEID-SECRET-rg"] = asyncio.Event()  # the restore waits on the .ipa...
        calls.clear()
        await press(USR, f"{ui.tag_of(rid3)}:ra")
        await wait_for(lambda: mine(USR, jq.STAGING), tries=100)
        await press(OWNER, "adm:lm:uup:1")           # ...while the limit goes down
        gates["FILEID-SECRET-rg"].set()
        await wait_for(lambda: not a.tasks, tries=200)
        fetched = [c.file_id for c in of_type(GetFile)]
        jr = mine(USR, jq.STAGING)
        check("FILEID-SECRET-rg" in fetched and "FILEID-SECRET-rbig" not in fetched
              and jr and not jr[0].spec.get("files") and any("big.dylib" in t for t in texts(to(USR))),
              "Patch again: an add-on over the limit (lowered during the restore) is not fetched, and is named")
        for j_ in jr:
            j_.delete()
        a.sessions.pop(USR, None)
        os.remove(os.path.join(jobs2, ".recipes", f"{USR}.json"))

        # ----- a reply command to an .ipa (no job yet): features refused before the .ipa is fetched -----
        cached("FILEID-SECRET-rc", make_ipa("Acc", "com.example.acc"))
        for code in ("commands", "basic"):
            await press(OWNER, f"adm:fc:{code}:o")
            calls.clear()
            await m(USR, "/thin", reply_doc=doc("R.ipa", file_id="FILEID-SECRET-rc"))
            await wait_for(lambda: not a.tasks, tries=100)
            check(any("Not available" in t for t in texts(to(USR))) and getfiles() == 0 and not mine(USR),
                  f"feature {code} off: a reply command to an .ipa is refused before anything is fetched")
            await press(OWNER, f"adm:fc:{code}:e")

        # ----- cancelling from the panel: managers not a staff member's job -----
        jstaff = jq.create(jobs2, ADM, ADM)
        jstaff.set_status(jq.QUEUED)
        juser = jq.create(jobs2, USR, USR)
        juser.set_status(jq.QUEUED)
        calls.clear()
        await press(MGR, "adm:v:st")
        check(kb_data(MGR, ui.tag_of(juser.id)) and not kb_data(MGR, ui.tag_of(jstaff.id)),
              "stats & queue: a manager sees Cancel for a user's job, not a staff job")
        await press(MGR, f"adm:jk:{ui.tag_of(jstaff.id)}")
        check(not jstaff.cancel_requested(), "a manager's crafted cancel of a staff job is refused")
        await press(MGR, f"adm:jk:{ui.tag_of(juser.id)}")
        check(juser.cancel_requested(), "a manager cancels a user's job (the usual cancel path)")
        await press(OWNER, f"adm:jk:{ui.tag_of(jstaff.id)}")
        check(jstaff.cancel_requested(), "the owner cancels a staff job")
        jstaff.delete()
        juser.delete()

        # ----- broadcast -----
        a.store.users[G2]["last"] = clock[0]
        a.store.users[G1]["last"] = clock[0] - 200 * 86400  # not seen for 200 days: skipped
        send_fail[ADM] = TelegramForbiddenError(method=SendMessage(chat_id=ADM, text="x"), message="Forbidden: bot was blocked")
        flood = [1]

        def flood_once(method):
            flood[0] -= 1
            if flood[0] <= 0:
                send_fail.pop(MGR, None)
            return TelegramRetryAfter(method=method, message="Too Many Requests: retry after 1", retry_after=0)
        send_fail[MGR] = flood_once
        calls.clear()
        await press(OWNER, "adm:v:bc")
        await press(OWNER, "adm:bp")
        await m(OWNER, "Hello <b>BROADCAST-TEXT-SENTINEL</b>")
        await press(OWNER, "adm:ba:e")
        await press(OWNER, "adm:bq")
        await press(OWNER, "adm:bs")
        await wait_for(lambda: a.admin.bcast and a.admin.bcast.get("done"), tries=200)
        b = a.admin.bcast
        bsent = [c for c in calls if isinstance(c, SendMessage) and (c.text or "").startswith("Hello <b>BROADCAST")]
        got = {c.chat_id for c in bsent if id(c) not in refused}
        check(b["done"] and all(c.parse_mode is None for c in bsent), "broadcast: plain text (parse_mode None)")
        check(OWNER in got and G2 in got and MGR in got and G4 not in got and G1 not in got,
              f"broadcast: banned and long-unseen people skipped, a flood wait retried ({sorted(got)})")
        check(a.store.entry(ADM).get("blocked") is True and b["blocked"] == 1, "broadcast: Forbidden marks the user blocked")
        send_fail.clear()
        a.admin.rate = 0.2
        await press(OWNER, "adm:bp")
        await m(OWNER, "second BROADCAST-TEXT-SENTINEL")
        await press(OWNER, "adm:ba:e")
        await press(OWNER, "adm:bs")
        await press(OWNER, "adm:bx")
        await wait_for(lambda: a.admin.bcast.get("done"), tries=200)
        check(a.admin.bcast["stopped"] and a.admin.bcast["sent"] < a.admin.bcast["total"], "broadcast: Stop stops it")
        check(any(r.get("act") == "broadcast" and "BROADCAST" not in str(r.get("detail"))
                  for r in a.store.read_audit(20)), "broadcast: the audit keeps counts only")
        # Stop pressed during a flood wait: the retry is not sent
        def stop_in_wait(method):
            a.admin.bcast["stop"] = True
            return TelegramRetryAfter(method=method, message="Too Many Requests: retry after 1", retry_after=0)
        send_fail[OWNER] = stop_in_wait
        a.admin.rate = 0.0
        await press(OWNER, "adm:bp")
        await m(OWNER, "third BROADCAST-TEXT-SENTINEL")
        await press(OWNER, "adm:ba:e")
        calls.clear()
        await press(OWNER, "adm:bs")
        await wait_for(lambda: a.admin.bcast.get("done"), tries=200)
        tries_ = [c for c in calls if isinstance(c, SendMessage) and c.chat_id == OWNER
                  and (c.text or "").startswith("third BROADCAST")]
        check(len(tries_) == 1 and a.admin.bcast["stopped"],
              f"broadcast: Stop during a flood wait sends no retry ({len(tries_)} tries)")
        send_fail.pop(OWNER, None)
        a.admin.rate = 0.2
        # after a finished broadcast its sender can write and send another one
        calls.clear()
        await press(OWNER, "adm:bp")
        await m(OWNER, "third BROADCAST-TEXT-SENTINEL")
        check(kb_data(OWNER, "Send") == "adm:bq" and said(OWNER, "Preview"),
              "after a finished broadcast a new message shows its preview and Send again")
        await press(OWNER, "adm:bd")
        # the pace: about 20 a second, never faster than the rate
        check(admin.BROADCAST_RATE >= 0.05 and admin.BROADCAST_PROGRESS == 5.0,
              "broadcast pace: at most 20 messages a second, progress every 5 s")
        a.admin.rate = 0.1
        await press(OWNER, "adm:bp")
        await m(OWNER, "paced BROADCAST-TEXT-SENTINEL")
        await press(OWNER, "adm:ba:e")
        await press(OWNER, "adm:bs")
        await wait_for(lambda: a.admin.bcast.get("done"), tries=200)
        times = [t for t, c in send_times if (c.text or "").startswith("paced BROADCAST")]
        gaps = [y - x for x, y in zip(times, times[1:])]
        check(len(times) >= 3 and min(gaps) >= 0.1 - 0.03,
              f"broadcast: messages are spaced by the rate ({len(times)} sent, min gap {min(gaps or [0]):.3f} s)")
        # a sender who loses the broadcast permission stops their running broadcast
        a.admin.rate = 0.2
        await press(ADM, "adm:v:bc")
        await press(ADM, "adm:bp")
        await m(ADM, "admin BROADCAST-TEXT-SENTINEL")
        await press(ADM, "adm:ba:e")
        await press(ADM, "adm:bs")
        check(a.admin.bcast.get("running") and a.admin.bcast.get("by") == ADM, "an admin's broadcast is running")
        await press(OWNER, f"adm:ur:{ADM}:m")
        await wait_for(lambda: a.admin.bcast.get("done"), tries=200)
        check(a.admin.bcast["stopped"] and a.admin.bcast["sent"] < a.admin.bcast["total"],
              "broadcast: demoting its sender stops it")
        await press(OWNER, f"adm:ur:{ADM}:a")
        await press(ADM, "adm:v:bc")
        await press(ADM, "adm:bp")
        await m(ADM, "admin2 BROADCAST-TEXT-SENTINEL")
        await press(ADM, "adm:bs")
        check(a.admin.bcast.get("running") and a.admin.bcast.get("by") == ADM, "an admin's second broadcast is running")
        a.store.users[ADM]["role"] = "manager"  # a role change that bypasses the panel's own stop
        await wait_for(lambda: a.admin.bcast.get("done"), tries=200)
        check(a.admin.bcast["stopped"] and a.admin.bcast["sent"] < a.admin.bcast["total"],
              "broadcast: the send loop re-checks its sender's permission before every message")
        a.admin.drafts[ADM] = {"text": "late BROADCAST-TEXT-SENTINEL", "audience": "e"}
        check(a.admin.start_broadcast(ADM) == admin_ui.NO_ACCESS_ALERT and a.admin.bcast.get("by") == ADM
              and not a.admin.bcast.get("running"), "broadcast: start re-checks the permission (a press that waited)")
        a.admin.drafts.pop(ADM, None)
        await press(OWNER, f"adm:ur:{ADM}:a")
        a.admin.rate = 0.0

        # ----- refused people get a short message when the settings say so -----
        G5, G6 = 2008, 2009
        await press(OWNER, "adm:v:acc")
        await press(OWNER, "adm:gm:n")
        await press(OWNER, "adm:dr:m")
        calls.clear()
        await m(G5, "hello")
        await m(G5, "again")
        await m(G5, "/start")
        check(len(to(G5)) == 1 and said(G5, "private"), "deny reply 'message': one short reply, then quiet for 10 min")
        calls.clear()
        await press(G5, "x1y2z3:go")
        check(any("private" in t for t in alerts()), "deny reply 'message': a button gets an alert")
        await press(OWNER, "adm:gm:r")
        await m(G6, "/start")
        await press(G6, "acc:rq")
        calls.clear()
        await press(OWNER, f"adm:rd:{G6}")
        check(said(G6, "declined"), "deny reply 'message': a denied requester is told")
        await press(OWNER, "adm:dr:s")
        await press(OWNER, "adm:gm:n")
        # closed and silent: a former user's old job button stops spinning (empty answer), a stranger's gets nothing
        await press(OWNER, f"adm:ur:{USR}:n")
        calls.clear()
        await press(USR, "x1y2z3:go")
        check([type(c) for c in calls] == [AnswerCallbackQuery] and not of_type(AnswerCallbackQuery)[0].text,
              "closed + silent: a former user's button gets an empty answer (no spinner, no text)")
        calls.clear()
        await press(G6, "x1y2z3:go")
        check(calls == [], "closed + silent: a stranger's button still gets nothing")
        await press(OWNER, f"adm:ur:{USR}:u")

        # ----- the rest of the panel's buttons -----
        calls.clear()
        await press(OWNER, "adm:v:tx")
        await press(OWNER, "adm:tp")
        await m(OWNER, "Welcome <i>friends</i>")
        check(a.store.settings["texts"]["welcome_extra"] == "Welcome <i>friends</i>", "welcome line set by prompt")
        calls.clear()
        await m(USR, "/start")
        check(said(USR, "Welcome &lt;i&gt;friends&lt;/i&gt;"), "the welcome line is shown, escaped")
        await press(OWNER, "adm:tc")
        check(a.store.settings["texts"]["welcome_extra"] == "", "welcome line cleared")
        await press(OWNER, "adm:lp:gdj")
        await m(OWNER, "abc")
        check(any("Send a number" in t for t in texts(to(OWNER))), "a bad typed limit: the prompt says why")
        await m(OWNER, "7")
        check(a.store.settings["limits"]["guest"]["daily_jobs"] == 7, "a typed limit is saved")
        # an open prompt lets the bot's commands and files through (and closes)
        await press(OWNER, "adm:uf")
        calls.clear()
        await m(OWNER, "/status")
        check(OWNER not in a.admin.prompts and not said(OWNER, "No one with that id")
              and said(OWNER, "prompt was closed") and len(to(OWNER)) >= 2,
              "a prompt open: /status is answered as usual and the prompt closes")
        await press(OWNER, "adm:uf")
        jp = await upload_ipa(OWNER)
        check(jp is not None and OWNER not in a.admin.prompts, "a prompt open: an .ipa opens a job as usual")
        if jp is not None:
            jp.delete()
            a.sessions.pop(OWNER, None)
        await press(OWNER, "adm:ua")
        n0 = getfiles()
        await m(OWNER, document=doc("F.ipa", file_id="strangerfile"),
                forward={"type": "hidden_user", "date": int(time.time()), "sender_user_name": "h"})
        check(OWNER in a.admin.prompts and getfiles() == n0 and not mine(OWNER, jq.STAGING),
              "the add-user prompt still takes a forward (a forwarded .ipa never starts a job)")
        await press(OWNER, "adm:pc")
        await press(OWNER, "adm:uf")
        await m(OWNER, f"@user_{USR}")
        check(a.admin.state(OWNER)["view"] == "card" and a.admin.state(OWNER)["target"] == USR,
              "find a user by @username opens their card")
        a.store.users[USR]["day"] = access.utc_day(clock[0])
        a.store.users[USR]["today"] = 3
        await press(OWNER, f"adm:uz:{USR}")
        check(a.store.jobs_today(USR) == 0, "reset today's jobs")
        await press(OWNER, f"adm:ub:{G4}:0")
        check(not a.store.is_banned(G4), "unban")
        await press(OWNER, "adm:mp")
        await m(OWNER, "/cancel")
        check(OWNER not in a.admin.prompts and a.store.settings["maintenance"]["text"] == "",
              "/cancel drops an open prompt")
        jq_ = jq.create(jobs2, USR, USR)
        jq_.set_status(jq.QUEUED)
        calls.clear()
        await press(OWNER, f"adm:jc:{ui.tag_of(jq_.id)}")
        check(any("Cancel this job?" in t for t in texts(to(OWNER))) and not jq_.cancel_requested(),
              "cancel asks first")
        jq_.delete()
        await press(OWNER, "adm:v:ch")
        await press(OWNER, "adm:cr")
        check(a.admin.channel_status.get(CHAN) == "ok", "re-check: the bot is admin in the channel")
        await press(OWNER, f"adm:cx:{CHAN}")
        check(a.store.channels() == [], "a channel is removed")
        calls.clear()
        await press(OWNER, "adm:x")
        check(OWNER not in a.admin.panels and of_type(DeleteMessage), "Close removes the panel")
        await m(OWNER, "/admin")

        # ----- callback data and texts with many users and long names -----
        for i in range(60):
            a.store.users[9999999990000 + i] = {"name": "N" * 32, "first": clock[0], "last": clock[0], "day": "",
                                                 "today": 0, "total": 0, "req": clock[0]}
        datas = []
        for data in ("adm:h", "adm:v:us", "adm:ul:g:3", "adm:ul:r:0", "adm:v:rq", "adm:uc:9999999990001",
                     "adm:v:acc", "adm:v:ch", "adm:v:ft", "adm:v:lm", "adm:v:au", "adm:v:tx", "adm:v:mt"):
            calls.clear()
            await press(OWNER, data)
            for c in to(OWNER):
                check(len(c.text or "") <= 4096, f"panel {data}: text within 4096")
                if c.reply_markup is not None:
                    datas += [b_.callback_data for row in c.reply_markup.inline_keyboard for b_ in row if b_.callback_data]
        check(datas and all(len(d.encode()) <= 64 for d in datas), f"every panel button is at most 64 bytes ({len(datas)})")

        # ----- a corrupt settings file: owners only, .bad kept, a panel warning -----
        os.makedirs(state2, exist_ok=True)
        with open(os.path.join(state2, "settings.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        b2 = App(dataclasses.replace(cfg, jobs_dir=jobs2))
        b2.bot.session = FakeSession()
        check(b2.store.degraded and os.path.exists(os.path.join(state2, "settings.json.bad")),
              "corrupt settings: degraded, the bad file kept as .bad")
        calls.clear()
        await b2.dp.feed_update(b2.bot, msg(ADM, "/admin", first=NAME))
        await b2.dp.feed_update(b2.bot, msg(USR, "/start", first=NAME))
        check(calls == [], "corrupt settings: an admin and a user get nothing (owners only)")
        await b2.dp.feed_update(b2.bot, msg(OWNER, "/admin", first=NAME))
        check(any("couldn't be read" in t for t in texts(to(OWNER))), "corrupt settings: the owner's panel warns")
        await b2.dp.feed_update(b2.bot, cb(ADM, "adm:wc", message_id=b2.admin.panels.get(ADM, 5), first=NAME))
        check(b2.store.degraded, "an admin can't accept the state (owners only; they get nothing)")
        await b2.dp.feed_update(b2.bot, cb(OWNER, "adm:wc", message_id=b2.admin.panels.get(OWNER, 5), first=NAME))
        check(not b2.store.degraded, "the owner accepts the current state: the bot leaves owners-only mode")
        # a damaged users.json: what still decodes is salvaged, and the owner is told what accepting does
        state3, jobs3 = os.path.join(TMP, "state3"), os.path.join(TMP, "jobs3")
        os.makedirs(state3)
        with open(os.path.join(state3, "users.json"), "w", encoding="utf-8") as f:
            f.write('{"%d": {"role": "admin"}, "%d": {"banned": true}, "77' % (ADM, USR))
        b3 = App(dataclasses.replace(cfg, jobs_dir=jobs3, state_dir=state3))
        b3.bot.session = FakeSession()
        check(b3.store.degraded and b3.store.salvaged == {"entries": 2, "roles": 1, "bans": 1},
              "damaged users.json: degraded, one role and one ban salvaged")
        calls.clear()
        await b3.dp.feed_update(b3.bot, msg(OWNER, "/admin", first=NAME))
        check(any("1 role and 1 ban recovered" in t for t in texts(to(OWNER))),
              "damaged users.json: the owner's panel says what accepting keeps")
        calls.clear()
        await b3.dp.feed_update(b3.bot, cb(OWNER, "adm:wc", message_id=b3.admin.panels.get(OWNER, 5), first=NAME))
        check(not b3.store.degraded and b3.store.role_of(ADM) == "admin" and b3.store.is_banned(USR)
              and any("they were kept" in t for t in texts(to(OWNER))),
              "accepting a salvaged users.json keeps its roles and bans, and says so")
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check(NAME not in out and "BROADCAST-TEXT-SENTINEL" not in out and "FILEID-SECRET" not in out
          and "user_20" not in out and "acc_chan" not in out and "Chan" not in out,
          f"access: no names, usernames, texts, file ids or channel names in the logs ({len(out.splitlines())} lines)")


async def group_checks(check):
    """The bot inside groups (a separate App with its own jobs and state folders). The group flood
    limiter runs on a fast virtual clock (SCALE times real time) so its 3.5 s gaps and 10 s
    progress spacing are measured, not waited for."""
    import dataclasses
    import logging
    from aiogram.methods import LeaveChat
    from aiogram.types import ChatMemberAdministrator
    OWNER, ADM, MGR, USR, G1, G2, BAN = 111, 3001, 3002, 3003, 3004, 3005, 3006
    G3, G4, G5, REG = 3007, 3008, 3009, 3010
    REGNAME = "REGNAME-SENTINEL"
    NAME = "Gus-NAME-SENTINEL"
    TITLE = "TITLE-SENTINEL"
    TEXT = "TEXT-SENTINEL"
    SCALE = 50.0
    GA = {"id": -1001000000001, "type": "supergroup", "title": TITLE + "-A", "is_forum": True}
    GB = {"id": -1001000000002, "type": "supergroup", "title": TITLE + "-B"}
    GOLD = {"id": -4000001, "type": "group", "title": TITLE + "-OLD"}
    GNEW = {"id": -1001000000003, "type": "supergroup", "title": TITLE + "-OLD"}
    T = 7  # the forum topic everything in GA happens in
    jobs4, state4 = os.path.join(TMP, "jobs4"), os.path.join(TMP, "state4")
    os.makedirs(jobs4)
    a = App(dataclasses.replace(Config.from_env(), jobs_dir=jobs4, state_dir=state4))
    a.bot.session = FakeSession()
    a.poll = 0.05
    a.min_edit = 0.0
    a.gclock = lambda: time.perf_counter() * SCALE
    a.gsleep = lambda d: asyncio.sleep(d / SCALE)
    a.migrate_wait = 0.05  # the wait before leaving an unknown supergroup (a migration may be on its way)
    group_clock[0] = a.gclock
    group_log.clear()
    a.group_calls = []  # the limiter's own record: (start time, method) of each call into a group
    feed = lambda u: a.dp.feed_update(a.bot, u)  # noqa: E731
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    BOT_USER = {"id": BOT_ID, "is_bot": True, "first_name": "b", "username": BOT_USERNAME}
    n = [20000]

    def gmsg(uid, chat, text=None, document=None, photo=None, thread=None, reply_to=None, sender_chat=None,
             auto_fwd=False, is_bot=False, migrate_to=None, migrate_from=None, first=NAME):
        n[0] += 1
        m = {"message_id": n[0], "date": int(time.time()), "chat": chat,
             "from": {"id": uid, "is_bot": is_bot, "first_name": first}}
        if thread:
            m["message_thread_id"], m["is_topic_message"] = thread, True
        if reply_to is not None:
            m["reply_to_message"] = reply_to
        if sender_chat is not None:
            m["sender_chat"] = sender_chat
        if auto_fwd:
            m["is_automatic_forward"] = True
        if text is not None:
            m["text"] = text
            if text.startswith("/"):
                m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if document:
            m["document"] = document
        if photo:
            m["photo"] = [{"file_id": photo, "file_unique_id": photo, "width": 9, "height": 9, "file_size": 9}]
        if migrate_to:
            m["migrate_to_chat_id"] = migrate_to
        if migrate_from:
            m["migrate_from_chat_id"] = migrate_from
        return Update.model_validate({"update_id": n[0], "message": m})

    def to_panel(job, chat):
        return {"message_id": job.spec["panel"], "date": int(time.time()), "chat": chat, "from": BOT_USER,
                "text": "x"}

    def to_doc(mid_, chat, uid, d):
        return {"message_id": mid_, "date": int(time.time()), "chat": chat,
                "from": {"id": uid, "is_bot": False, "first_name": NAME}, "document": d}

    def gcb(uid, data, chat, message_id):
        n[0] += 1
        return Update.model_validate({"update_id": n[0], "callback_query": {
            "id": str(n[0]), "chat_instance": "c", "data": data,
            "from": {"id": uid, "is_bot": False, "first_name": NAME},
            "message": {"message_id": message_id, "date": int(time.time()), "chat": chat, "text": "x"}}})

    def cm(status):
        if status == "administrator":
            flags = {k: True for k, f in ChatMemberAdministrator.model_fields.items()
                     if f.is_required() and f.annotation is bool}
            return {**flags, "status": "administrator", "user": BOT_USER}
        if status == "kicked":
            return {"status": "kicked", "user": BOT_USER, "until_date": 0}
        return {"status": status, "user": BOT_USER}

    def added(chat, by, old="left", new="member"):
        n[0] += 1
        return Update.model_validate({"update_id": n[0], "my_chat_member": {
            "chat": chat, "from": {"id": by, "is_bot": False, "first_name": NAME}, "date": int(time.time()),
            "old_chat_member": cm(old), "new_chat_member": cm(new)}})

    def to(chat_id):
        return [c for c in calls if isinstance(c, (SendMessage, EditMessageText, SendDocument))
                and c.chat_id == chat_id]

    def said(chat_id, text):
        return any(text in (getattr(c, "text", None) or getattr(c, "caption", None) or "") for c in to(chat_id))

    def alerts():
        return [x.text or "" for x in of_type(AnswerCallbackQuery) if x.show_alert]

    def getfiles():
        return len(of_type(GetFile))

    def mine(uid, state=None):
        return [j for j in jq.all_jobs(jobs4) if j.spec.get("user_id") == uid and (state is None or j.state == state)]

    def ipa_doc(uid, name="G.ipa"):
        fid = f"FILEID-SECRET-g-{uid}-{os.urandom(3).hex()}"
        cached(fid, make_ipa("Grp", "com.example.grp"))
        return doc(name, file_id=fid)

    async def send_ipa(uid, chat, thread=T):
        d = ipa_doc(uid)
        u = gmsg(uid, chat, document=d, thread=thread if chat is GA else None)
        await feed(u)
        st = mine(uid, jq.STAGING)
        return (st[0] if st else None), u.message.message_id, d

    async def finish(job, sent_wait=200):
        job.reload()
        with open(job.p("out", "patched.ipa"), "wb") as f:
            f.write(b"patched")
        job.set_status(jq.DONE, result="out/patched.ipa", size=7, log=[], started=time.time() - 3,
                       finished=time.time(), reason="ok")
        for _ in range(sent_wait):
            if not os.path.exists(job.path):
                return True
            await asyncio.sleep(0.05)
        return False

    try:
        # ----- defaults: groups off, every group update is ignored exactly as before -----
        calls.clear()
        cached("FILEID-SECRET-g0", make_ipa())
        await feed(gmsg(OWNER, GA, "/start", thread=T))
        await feed(gmsg(G1, GA, document=doc("x.ipa", file_id="FILEID-SECRET-g0"), thread=T))
        await feed(gcb(OWNER, "abcdef:go", GA, 5))
        await feed(gcb(OWNER, "adm:v:gr", GA, 5))
        await feed(added(GA, OWNER))
        await feed(added(GB, G1))
        await feed(gmsg(OWNER, GOLD, migrate_to=GNEW["id"]))
        check(calls == [] and getfiles() == 0 and not jq.all_jobs(jobs4) and G1 not in a.store.users
              and not a.store.pending_groups(),
              "groups off (default): group updates reach no handler, no call, nothing fetched or stored")

        # ----- the owner turns groups on from the panel -----
        for uid_, role in ((ADM, "admin"), (MGR, "manager"), (USR, "user")):
            a.store.set_role(OWNER, uid_, role)
        a.store.set_banned(OWNER, BAN, True)
        await feed(msg(OWNER, "/admin"))
        await feed(cb(OWNER, "adm:v:gr", message_id=a.admin.panels[OWNER]))
        await feed(cb(OWNER, "adm:ge:1", message_id=a.admin.panels[OWNER]))
        check(a.store.groups_enabled(), "the owner turns groups on (adm:ge:1)")

        # ----- enabled, group not allowed: ignored; added by a stranger: the bot leaves -----
        calls.clear()
        await feed(gmsg(G1, GA, document=ipa_doc(G1), thread=T))
        await feed(gmsg(G1, GA, "/start", thread=T))
        check(calls == [] and getfiles() == 0, "a group that isn't allowed: nothing at all")
        await feed(added(GB, G1))
        leaves = of_type(LeaveChat)
        check(len(leaves) == 1 and leaves[0].chat_id == GB["id"] and a.store.group(GB["id"]) is None,
              "added by someone who can't allow groups: the bot leaves (leave_unknown)")

        # ----- added by the owner: pending, Allow in private, then it works -----
        calls.clear()
        members[(GA["id"], BOT_ID)] = "administrator"
        await feed(added(GA, OWNER))
        offer = [c for c in to(OWNER) if isinstance(c, SendMessage) and c.reply_markup is not None]
        allow = next((b_.callback_data for c in offer for row in c.reply_markup.inline_keyboard for b_ in row
                      if b_.callback_data and b_.callback_data.startswith("adm:ga:")), None)
        check(a.store.is_pending_group(GA["id"]) and allow == f"adm:ga:{GA['id']}",
              "added by the owner: pending, and the owner gets Allow / Ignore in private")
        calls.clear()
        await feed(cb(OWNER, allow, message_id=sent_ids[id(offer[-1])]))
        await wait_for(lambda: (a.store.group(GA["id"]) or {}).get("can_read") is True)
        g = a.store.group(GA["id"])
        check(g is not None and not a.store.is_pending_group(GA["id"]) and g["rule"] == "members"
              and g["deliver"] == "private", "Allow: the group is allowed (rule members, apps in private)")
        check(g is not None and g.get("can_read") is True, "allowed: can_read recorded (the bot is an admin there)")
        check(any(isinstance(c, EditMessageText) and c.chat_id == OWNER and c.reply_markup is None
                  and "Allowed" in (c.text or "") for c in calls), "the Allow message says Allowed, no buttons left")
        # staff /start in a group that isn't allowed: the Allow offer in private, nothing in the group
        calls.clear()
        await feed(gmsg(ADM, GB, "/start"))
        check(a.store.is_pending_group(GB["id"]) and to(GB["id"]) == []
              and any("adm:ga:" in (b_.callback_data or "") for c in to(ADM) if c.reply_markup
                      for row in c.reply_markup.inline_keyboard for b_ in row),
              "an admin's /start in an unknown group: pending, Allow offered in private, silent in the group")
        a.store.allow_group(OWNER, GB["id"], "x")

        # ----- the rights notice: only its own user can accept it -----
        calls.clear()
        await feed(gmsg(G1, GA, "/start", thread=T))
        terms = [c for c in to(GA["id"]) if c.reply_markup is not None]
        agree = terms[-1].reply_markup.inline_keyboard[0][0].callback_data if terms else None
        check(agree == f"acc:ok:{G1}" and terms[-1].message_thread_id == T,
              "a guest's /start: the rights notice addressed to them, in the topic")
        calls.clear()
        await feed(gcb(G2, agree, GA, sent_ids[id(terms[-1])]))
        check(not (a.store.users.get(G1) or {}).get("terms") and alerts(), "someone else can't accept it for them")
        calls.clear()
        await feed(gcb(G1, agree, GA, sent_ids[id(terms[-1])]))
        check((a.store.users.get(G1) or {}).get("terms") is True and any("Thanks" in x for x in alerts()),
              "they accept it themselves")
        order = [type(c) for c in calls if isinstance(c, (AnswerCallbackQuery, EditMessageReplyMarkup))]
        check(order[:2] == [AnswerCallbackQuery, EditMessageReplyMarkup],
              "accepting in a group: the press is answered before the notice's keyboard edit waits on the limiter")
        for uid_ in (G2, BAN, USR):
            a.store.accept_terms(uid_)

        # ----- gate buttons naming someone else: never a registry lookup by id -----
        a.store.seen(REG, REGNAME)  # someone who only ever used the bot in private
        calls.clear()
        await feed(gcb(G2, f"acc:ok:{REG}", GA, 5))
        await feed(gcb(G2, "acc:ok:987654321", GA, 6))
        al = alerts()
        check(len(al) == 2 and al[0] == al[1] and REGNAME not in "".join(al) and "belongs to" not in al[0],
              "a crafted 'acc:ok:<id>' in a group: the same fixed alert for a known and an unknown id, no name")
        calls.clear()
        await feed(gmsg(G3, GA, "/start", thread=T, first="Third"))
        notice3 = [c for c in to(GA["id"]) if c.reply_markup is not None]
        calls.clear()
        await feed(gcb(G2, f"acc:ok:{G3}", GA, sent_ids[id(notice3[-1])]))
        check(any("belongs to" in x and "Third" in x for x in alerts())
              and not (a.store.users.get(G3) or {}).get("terms"),
              "someone else pressing a rights notice the bot sent: 'belongs to <first name>', nothing changes")
        calls.clear()
        await feed(gcb(BAN, f"acc:ok:{BAN}", GA, 5))
        await feed(gcb(BAN, f"acc:ok:{G3}", GA, sent_ids[id(notice3[-1])]))
        answers = of_type(AnswerCallbackQuery)
        check(len(answers) == 2 and all(not x.text and not x.show_alert for x in answers)
              and not [c for c in calls if not isinstance(c, AnswerCallbackQuery)],
              "a banned user's gate buttons in a group: an empty answer, nothing that tells them they are banned")

        # ----- the users registry: only admitted users, only for messages meant for the bot -----
        calls.clear()
        await feed(gmsg(G4, GA, photo="FILEID-SECRET-g-chat", thread=T))
        await feed(gmsg(G4, GA, document=doc("notes.pdf", file_id="FILEID-SECRET-g-pdf"), thread=T))
        await feed(gmsg(G4, GA, "/start@other_bot", thread=T))
        check(G4 not in a.store.users and G3 not in a.store.users,
              "group senders who were refused (terms) are not registered")
        a.store.set_setting(OWNER, ("access", "terms"), False)
        await feed(gmsg(G5, GA, photo="FILEID-SECRET-g-chat2", thread=T))
        await feed(gmsg(G5, GA, document=doc("notes.pdf", file_id="FILEID-SECRET-g-pdf2"), thread=T))
        await feed(gmsg(G5, GA, "/rules", thread=T))
        check(G5 not in a.store.users,
              "an admitted member's photos, files and bare commands that aren't the bot's: not registered")
        await feed(gmsg(G5, GA, "/status", thread=T))
        check(G5 in a.store.users, "a command for the bot registers them")
        a.store.set_setting(OWNER, ("access", "terms"), True)
        a.store.mark_blocked(USR, True)
        await feed(gmsg(USR, GA, "/status", thread=T))
        check((a.store.users.get(USR) or {}).get("blocked") is True,
              "group activity never clears 'blocked' (only a private update does)")
        a.store.mark_blocked(USR, False)

        # ----- a guest's job in the group: panel in the topic, answering their .ipa -----
        calls.clear()
        j1, ipa_mid, _ = await send_ipa(G1, GA)
        p1 = [c for c in to(GA["id"]) if isinstance(c, SendMessage)]
        check(j1 is not None and j1.spec.get("chat_id") == GA["id"] and j1.spec.get("thread_id") == T
              and getfiles() == 1, "a guest's .ipa in the group opens a job there (rule members)")
        check(len(p1) == 1 and p1[0].message_thread_id == T and p1[0].reply_parameters is not None
              and p1[0].reply_parameters.message_id == ipa_mid,
              "one panel message, in the topic, answering their .ipa (then edited in place)")
        check(any(NAME in (c.text or "") and "app" in (c.text or "") for c in to(GA["id"])),
              "the group panel says whose app it is")
        tag1 = ui.tag_of(j1.id)
        j1.reload()
        panel1 = j1.spec["panel"]
        check(not any("Library" in (b_.text or "") or "Patch again" in (b_.text or "")
                      for c in to(GA["id"]) if c.reply_markup for row in c.reply_markup.inline_keyboard for b_ in row),
              "no library / presets / Patch again buttons on a group panel")

        # ----- another member pressing it: an alert, nothing changes -----
        calls.clear()
        await feed(gcb(G2, f"{tag1}:p:o", GA, panel1))
        await feed(gcb(G2, f"{tag1}:x!", GA, panel1))
        check(sum("belongs to" in x for x in alerts()) == 2 and os.path.isdir(j1.path)
              and mine(G1, jq.STAGING), "another member's presses (even a crafted discard) get 'belongs to', no change")
        check(not any(isinstance(c, (EditMessageText, SendMessage)) and c.chat_id == GA["id"] for c in calls),
              "and the panel is not touched")

        # ----- private-only features refused in the group through every path -----
        calls.clear()
        for data in ("p:b", "p:s", "ps", "lb:abcdef", "pa:abcdef", "ra!"):
            await feed(gcb(G1, f"{tag1}:{data}", GA, panel1))
        await feed(gcb(G1, f"{tag1}:ra", GA, panel1))
        check(len(alerts()) == 7 and all(x == ui.PRIVATE_ONLY_ALERT for x in alerts()),
              f"library, presets, Patch again buttons: 'Open me in private' ({len(alerts())} alerts)")
        calls.clear()
        await feed(gmsg(G1, GA, "/igg /thin", thread=T))
        check(said(GA["id"], "Open me in private"), "a command message in the group: 'Open me in private'")
        calls.clear()
        await feed(gmsg(G1, GA, "/library", thread=T))
        check(said(GA["id"], "Open me in private") and BOT_USERNAME in "".join(t for t in texts(to(GA["id"]))),
              "/library in the group: 'Open me in private' with the link")
        calls.clear()
        await feed(gmsg(G2, GA, "/igg", thread=T, reply_to=to_doc(ipa_mid, GA, G1, doc("G.ipa"))))
        check(said(GA["id"], "Open me in private") and not mine(G2), "a reply command to an .ipa: refused, no job")
        check(not os.path.exists(os.path.join(jobs4, ".library")) and not os.path.exists(os.path.join(jobs4, ".presets"))
              and not os.path.exists(os.path.join(jobs4, ".recipes")), "nothing private was read or written")

        # ----- prompts: only a reply by the same user to the prompt counts -----
        await feed(gcb(G1, f"{tag1}:v:n", GA, panel1))
        check(said(GA["id"], "Reply to this message"), "a prompt in a group asks for a reply")
        j1.reload()
        await feed(gmsg(G1, GA, "Plain" + TEXT, thread=T))
        await feed(gmsg(G2, GA, "Other" + TEXT, thread=T, reply_to=to_panel(j1, GA)))
        j1.reload()
        check("name" not in (j1.spec.get("options") or {}), "a random message or someone else's reply is ignored")
        await feed(gmsg(G1, GA, "Hello", thread=T, reply_to=to_panel(j1, GA)))
        j1.reload()
        check((j1.spec.get("options") or {}).get("name") == "Hello", "their own reply to the prompt sets the value")

        # ----- add-ons: only from the job's owner in that chat -----
        calls.clear()
        cached("FILEID-SECRET-g-deb2", b"deb2")
        await feed(gmsg(G2, GA, document=doc("other.deb", file_id="FILEID-SECRET-g-deb2"), thread=T))
        check(getfiles() == 0 and calls == [], "someone else's tweak in the group is ignored (no download, no reply)")
        cached("FILEID-SECRET-g-deb1", b"deb1")
        await feed(gmsg(G1, GA, document=doc("tw.deb", file_id="FILEID-SECRET-g-deb1"), thread=T))
        j1.reload()
        check(j1.spec.get("files") == ["tw.deb"], "the job's owner adds a tweak in the group")
        await feed(gmsg(G2, GA, photo="FILEID-SECRET-g-ph", thread=T))
        check(getfiles() == 1, "a random photo in the group is ignored")

        # ----- one setup per user across chats -----
        calls.clear()
        cached("FILEID-SECRET-g-own", make_ipa())
        await feed(msg(OWNER, document=doc("O.ipa", file_id="FILEID-SECRET-g-own")))
        own = mine(OWNER, jq.STAGING)
        n_get = getfiles()
        await feed(gmsg(OWNER, GA, document=ipa_doc(OWNER), thread=T))
        check(len(own) == 1 and getfiles() == n_get and mine(OWNER, jq.STAGING)[0].id == own[0].id
              and mine(OWNER, jq.STAGING)[0].spec["chat_id"] == OWNER and said(GA["id"], "another chat"),
              "the owner's private setup: an .ipa in a group gets 'set up in another chat', nothing replaced or fetched")
        await feed(msg(OWNER, "/cancel"))
        # the owner's private library and default preset never reach a group
        a.save_library(OWNER, [{"id": "a1b2c3", "name": "LIBMARK.deb", "stored_name": "libsent.deb",
                                 "kind": "files", "size": 3, "file_id": "FILEID-SECRET-lib", "saved_at": time.time(),
                                 "cmd": "libsent"}])
        a.save_presets(OWNER, [{"id": "b1c2d3", "name": "PSETMARK", "cmd": "psent",
                                "options": {"fakesign": True}, "touched": ["fakesign"], "items": ["a1b2c3"],
                                "labels": {"a1b2c3": "LIBMARK.deb"}, "bundles": [], "created": time.time()}],
                       "b1c2d3")
        cached("FILEID-SECRET-lib", b"lib")
        calls.clear()
        jo, _, _ = await send_ipa(OWNER, GA)
        await wait_for(lambda: not a.tasks, tries=40)
        jo.reload()
        check(jo is not None and not (jo.spec.get("options") or {}) and not jo.spec.get("files")
              and getfiles() == 1, "the owner's default preset is not auto-applied in a group")
        for data in ("p:b", "p:s", "pa:b1c2d3", "lb:a1b2c3"):
            await feed(gcb(OWNER, f"{ui.tag_of(jo.id)}:{data}", GA, jo.spec["panel"]))
        await feed(gmsg(OWNER, GA, "/libsent", thread=T))
        await feed(gmsg(OWNER, GA, "/psent /go", thread=T))
        await feed(gmsg(OWNER, GA, "/library", thread=T))
        jo.reload()
        gtext = " ".join(texts(to(GA["id"])))
        check(getfiles() == 1 and not jo.spec.get("files") and not (jo.spec.get("options") or {})
              and jo.state == jq.STAGING and "LIBMARK" not in gtext and "PSETMARK" not in gtext and "libsent" not in gtext and "psent" not in gtext,
              "library and preset buttons, commands and /library in a group: refused, nothing shown or fetched")
        await feed(gcb(OWNER, f"{ui.tag_of(jo.id)}:x!", GA, jo.spec["panel"]))
        calls.clear()
        await feed(gmsg(G1, GB, document=ipa_doc(G1)))
        check(getfiles() == 0 and said(GB["id"], "another chat") and mine(G1, jq.STAGING)[0].spec["chat_id"] == GA["id"],
              "a setup in one group: an .ipa in another group gets the same notice")

        # an old private Patch again button never replaces the group setup
        rec = {"user_id": G1, "job_id": jq.create(jobs4, G1, G1).id, "saved": time.time(),
               "ipa": {"file_id": "FILEID-SECRET-g-rec", "name": "R.ipa", "size": 10}, "options": {},
               "touched": [], "items": []}
        jq.load(jobs4, rec["job_id"]).delete()
        a.save_recipe(G1, rec)
        a.store.set_role(OWNER, G1, "user")  # so private chats admit them
        calls.clear()
        await feed(cb(G1, f"{ui.tag_of(rec['job_id'])}:ra", message_id=5))
        check(any("another chat" in x for x in alerts()) and getfiles() == 0
              and mine(G1, jq.STAGING)[0].id == j1.id, "private Patch again with a group setup: refused, nothing replaced")
        a.store.set_role(OWNER, G1, None)
        a.save_recipe(G1, None)
        # '/cancel /x' in a group is a command message (refused), never a cancel
        await feed(gmsg(G1, GA, "/cancel /igg", thread=T))
        check(mine(G1, jq.STAGING) and mine(G1, jq.STAGING)[0].id == j1.id, "'/cancel /igg' in a group does not cancel")
        # an image file is the icon only as a reply to the icon prompt
        await feed(gcb(G1, f"{tag1}:u:k", GA, panel1))
        cached("FILEID-SECRET-g-png", b"png")
        n_get = getfiles()
        await feed(gmsg(G1, GA, document=doc("i.png", file_id="FILEID-SECRET-g-png"), thread=T))
        check(getfiles() == n_get, "an image file without replying to the icon prompt is ignored")
        cached("FILEID-SECRET-g-icon", b"jpg")
        j1.reload()
        await feed(gmsg(G1, GA, photo="FILEID-SECRET-g-icon", thread=T, reply_to=to_panel(j1, GA)))
        j1.reload()
        check(j1.spec.get("icon") == "icon.png", "a photo replying to the icon prompt is the new icon")
        await feed(gcb(G1, f"{tag1}:p:h", GA, panel1))
        # a flood wait in the group: presses fail at once and never push the wait back
        a.hold(GA["id"], 1.0)
        until = a.hold_until[GA["id"]]
        calls.clear()
        for _ in range(3):
            await feed(gcb(G1, f"{tag1}:p:o", GA, panel1))
        check(not to(GA["id"]) and a.hold_until.get(GA["id"]) == until,
              "a held group: presses send nothing and the flood wait is not extended")
        await asyncio.sleep(1.1)
        await feed(gcb(G1, f"{tag1}:p:h", GA, panel1))
        check(any(isinstance(c, EditMessageText) for c in to(GA["id"])), "after the wait the panel is edited again")

        # ----- start and private delivery -----
        calls.clear()
        await feed(gcb(G1, f"{tag1}:go", GA, panel1))
        j1.reload()
        check(j1.state == jq.QUEUED, "Start in the group queues the job")
        check(not os.path.exists(os.path.join(jobs4, ".recipes", f"{G1}.json")),
              "a group job leaves no Patch again recipe")
        calls.clear()
        check(await finish(j1), "the group job is delivered")
        docs = of_type(SendDocument)
        check(len(docs) == 1 and docs[0].chat_id == G1 and docs[0].reply_parameters is None,
              "deliver private: the .ipa goes to the user's private chat")
        check(said(GA["id"], "Sent to you in private"), "the group panel says 'Sent to you in private'")

        # ----- private delivery refused (never started the bot): in the group with a note -----
        j2, ipa2, _ = await send_ipa(G2, GA)
        await feed(gcb(G2, f"{ui.tag_of(j2.id)}:go", GA, j2.spec["panel"]))
        doc_forbidden.add(G2)
        calls.clear()
        check(await finish(j2), "the fallback job is delivered")
        doc_forbidden.discard(G2)
        docs = [c for c in of_type(SendDocument) if id(c) not in refused]
        check(len(docs) == 1 and docs[0].chat_id == GA["id"] and docs[0].message_thread_id == T
              and docs[0].reply_parameters.message_id == ipa2 and "in private" in (docs[0].caption or ""),
              "Forbidden in private: sent in the group, in the topic, answering the .ipa, with a note")

        # ----- deliver in the group -----
        await feed(cb(OWNER, f"adm:gd:{GA['id']}:g", message_id=a.admin.panels[OWNER]))
        check(a.store.group(GA["id"])["deliver"] == "group", "the owner sets the group to deliver in the group")
        j3, ipa3, _ = await send_ipa(USR, GA)
        await feed(gcb(USR, f"{ui.tag_of(j3.id)}:go", GA, j3.spec["panel"]))
        calls.clear()
        check(await finish(j3), "the deliver-in-group job is delivered")
        docs = of_type(SendDocument)
        check(len(docs) == 1 and docs[0].chat_id == GA["id"] and docs[0].reply_parameters.message_id == ipa3
              and docs[0].message_thread_id == T, "deliver group: a reply to the user's .ipa, in the topic")
        a.store.set_group(OWNER, GA["id"], "deliver", "private")

        # ----- refusals: anonymous admin, channel forward, other bots, banned, roles only, paused -----
        calls.clear()
        anon = 1087968824
        await feed(gmsg(anon, GA, document=ipa_doc(anon), thread=T, sender_chat=GA, is_bot=True, first="Group"))
        await feed(gmsg(anon, GA, "/start", thread=T, sender_chat=GA, is_bot=True, first="Group"))
        check(sum("Remain anonymous" in t for t in texts(to(GA["id"]))) == 1 and getfiles() == 0,
              "an anonymous admin gets the 'Remain anonymous' notice once, nothing fetched")
        calls.clear()
        await feed(gmsg(777000, GA, "/start", thread=T, auto_fwd=True,
                        sender_chat={"id": -1007770002, "type": "channel", "title": TITLE}))
        await feed(gmsg(9999, GA, document=ipa_doc(9999), thread=T, is_bot=True))
        await feed(gmsg(BAN, GA, "/start", thread=T))
        await feed(gmsg(BAN, GA, document=ipa_doc(BAN), thread=T))
        check(calls == [] and getfiles() == 0, "a channel's automatic forward, another bot, a banned user: nothing")
        await feed(gmsg(OWNER, GA, "/admin", thread=T))
        await feed(gcb(OWNER, "adm:v:gr", GA, 5))
        await feed(gcb(OWNER, f"adm:gp:{GA['id']}:1", GA, 5))
        check(calls == [] and not a.store.group(GA["id"])["paused"],
              "/admin and panel buttons in a group: ignored, even for the owner")
        a.store.set_group(OWNER, GA["id"], "rule", "roles")
        calls.clear()
        await feed(gmsg(G2, GA, "/start", thread=T))
        await feed(gmsg(G2, GA, document=ipa_doc(G2), thread=T))
        check(said(GA["id"], "only for the bot's users") and getfiles() == 0 and not mine(G2, jq.STAGING),
              "rule roles: a guest's /start gets the reason; their .ipa nothing")
        jr, _, _ = await send_ipa(USR, GA)
        check(jr is not None and getfiles() == 1, "rule roles: a user with a role is admitted")
        await feed(gmsg(USR, GA, "/cancel", thread=T))
        check(not mine(USR, jq.STAGING), "/cancel in the group discards their setup there")
        a.store.set_group(OWNER, GA["id"], "rule", "members")
        a.store.set_group(OWNER, GA["id"], "paused", True)
        calls.clear()
        await feed(gmsg(G1, GA, document=ipa_doc(G1), thread=T))
        await feed(gmsg(USR, GA, "/start", thread=T))
        check(getfiles() == 0 and said(GA["id"], "not taking"), "a paused group: no jobs; /start says so")
        a.store.set_group(OWNER, GA["id"], "paused", False)

        # ----- two jobs in one group: the flood limiter -----
        ja, _, _ = await send_ipa(G1, GA)
        jb, _, _ = await send_ipa(G2, GA)
        await feed(gcb(G1, f"{ui.tag_of(ja.id)}:go", GA, ja.spec["panel"]))
        await feed(gcb(G2, f"{ui.tag_of(jb.id)}:go", GA, jb.spec["panel"]))
        for j in (ja, jb):
            j.reload()
        check(ja.state == jq.QUEUED and jb.state == jq.QUEUED, "two jobs queued in one group")
        for i in range(60):
            for j in (ja, jb):
                j.set_status(jq.RUNNING, started=time.time() - 1, stage="patch", progress={"done": i + 1})
            await asyncio.sleep(0.025)
        done = await asyncio.gather(finish(ja), finish(jb))
        check(all(done), "both delivered")
        gcalls = [(t, c) for t, c in a.group_calls if App.limited_chat(c) == GA["id"]]
        gaps = [b_[0] - a_[0] for a_, b_ in zip(gcalls, gcalls[1:])]
        check(len(gcalls) > 20 and min(gaps) >= 3.5 - 1e-6,
              f"every call into the group is >= 3.5 s after the previous one ({len(gcalls)} calls, "
              f"min gap {min(gaps):.2f} s virtual)")
        prog = {}
        for t, c in gcalls:
            if isinstance(c, EditMessageText) and "Injecting" in (c.text or ""):
                prog.setdefault(c.message_id, []).append(t)
        pgaps = [y - x for ts in prog.values() for x, y in zip(ts, ts[1:])]
        check(len(prog) == 2 and pgaps and min(pgaps) >= 10.0 - 1e-6,
              f"progress edits in a group are >= 10 s apart per job ({sum(map(len, prog.values()))} edits)")
        logged = [c for _, c in gcalls]
        check(all(any(c is x for _, x in group_log) for c in logged)
              and all(any(c is x for _, x in a.group_calls) for _, c in group_log if App.limited_chat(c) is not None),
              "every write into a group went through the limiter (its record matches the fake API's)")
        sends = [c for c in logged if isinstance(c, (SendMessage, SendDocument))]
        check(sends and all(c.message_thread_id == T for c in sends),
              f"every message into the forum group went to the user's topic ({len(sends)})")

        from bot import main as bot_main
        check(bot_main.GROUP_GAP == 3.5 and bot_main.GROUP_PROGRESS == 10.0
              and a.group_gap == 3.5 and a.group_progress == 10.0,
              "the group limits are 3.5 s between calls and 10 s between progress edits")

        # ----- a flood wait that starts while other calls are already waiting for their slot -----
        GX = -1001000000099
        from aiogram.methods import EditMessageText as _Edit, SendDocument as _Doc
        went = []  # (gclock(), label) of every call the limiter let through to the 'API'

        def fake(label, flood=0):
            async def call():
                went.append((a.gclock(), label))
                if flood:
                    await asyncio.sleep(0.02)  # the others reserve their slots meanwhile
                    raise TelegramRetryAfter(method=_Edit(chat_id=GX, message_id=1, text="x"),
                                             message="Too Many Requests", retry_after=flood)
                return True
            return call

        async def via(method, label, flood=0):
            try:
                return await a.limit(method, fake(label, flood))
            except TelegramRetryAfter as e:
                return e
        t1 = asyncio.create_task(via(_Edit(chat_id=GX, message_id=1, text="1"), "e1", flood=30))
        await asyncio.sleep(0)
        t2 = asyncio.create_task(via(_Edit(chat_id=GX, message_id=2, text="2"), "e2"))
        t3 = asyncio.create_task(via(_Doc(chat_id=GX, document="FILEID-SECRET-x"), "doc"))
        await asyncio.sleep(0)
        r1, r2, r3 = await asyncio.gather(t1, t2, t3)
        t_flood = next(t for t, x in went if x == "e1")
        t_doc = next((t for t, x in went if x == "doc"), None)
        check(isinstance(r1, TelegramRetryAfter) and type(r2).__name__ == "GroupHeld"
              and [x for _, x in went] == ["e1", "doc"],
              "a 429 while another edit waits for its slot: that edit never reaches the API during the wait")
        check(r3 is True and t_doc is not None and t_doc >= t_flood + 30 - 1e-6,
              "the waiting document goes out only after the flood wait ends")
        a.hold_until.pop(GX, None)

        # ----- a press in a busy group: answered before the panel edit waits for the slot -----
        jc, _, _ = await send_ipa(G1, GA)
        jc.reload()
        tagc = ui.tag_of(jc.id)
        a.store.set_setting(OWNER, ("features", "edits"), "staff")
        for data, want_alert in (("v:n", True), ("p:o", False)):
            a.next_slot[GA["id"]] = a.gclock() + 30  # the group's queue is ~30 s long
            calls.clear()
            await feed(gcb(G1, f"{tagc}:{data}", GA, jc.spec["panel"]))
            kinds = [type(c).__name__ for c in calls if isinstance(c, AnswerCallbackQuery)
                     or (isinstance(c, EditMessageText) and c.chat_id == GA["id"])]
            ans = of_type(AnswerCallbackQuery)
            check(kinds[:2] == ["AnswerCallbackQuery", "EditMessageText"] and len(ans) == 1
                  and bool(ans[0].show_alert) == want_alert and (bool(ans[0].text) == want_alert),
                  f"a press in a busy group ({data}): answered once, before the edit waits "
                  f"({'with its alert' if want_alert else 'spinner stopped'})")
        a.store.set_setting(OWNER, ("features", "edits"), "everyone")
        # Start with the queue full (the finding's case): the queue_full alert arrives before the edit waits
        other = jq.create(jobs4, G2, G2)
        other.set_status(jq.QUEUED)
        a.store.set_setting(OWNER, ("limits", "queue"), 1)
        a.next_slot[GA["id"]] = a.gclock() + 30
        calls.clear()
        await feed(gcb(G1, f"{tagc}:go", GA, jc.spec["panel"]))
        kinds = [type(c).__name__ for c in calls if isinstance(c, AnswerCallbackQuery)
                 or (isinstance(c, EditMessageText) and c.chat_id == GA["id"])]
        ans = of_type(AnswerCallbackQuery)
        jc.reload()
        check(jc.state == jq.STAGING and kinds[:2] == ["AnswerCallbackQuery", "EditMessageText"] and len(ans) == 1
              and ans[0].show_alert and ans[0].text,
              "Start with the queue full in a busy group: the queue-full alert is answered before the edit waits")
        a.store.set_setting(OWNER, ("limits", "queue"), 3)
        other.delete()
        await feed(gcb(G1, f"{tagc}:x!", GA, jc.spec["panel"]))

        # ----- a group becomes a supergroup: the group id and a running job move -----
        a.store.allow_group(OWNER, GOLD["id"], "old")
        jm, _, _ = await send_ipa(USR, GOLD)
        await feed(gcb(USR, f"{ui.tag_of(jm.id)}:go", GOLD, jm.spec["panel"]))
        jm.reload()
        jm.set_status(jq.RUNNING, started=time.time(), stage="check")
        await feed(gmsg(USR, GOLD, migrate_to=GNEW["id"]))
        await feed(gmsg(USR, GNEW, migrate_from=GOLD["id"]))
        jm.reload()
        check(a.store.group(GNEW["id"]) is not None and a.store.group(GOLD["id"]) is None
              and jm.spec.get("chat_id") == GNEW["id"], "migration: the stored group id and the running job's chat move")
        calls.clear()
        check(await finish(jm), "the migrated job is delivered")
        check(of_type(SendDocument)[0].chat_id == USR and to(GNEW["id"]),
              "after migration: the app goes to the user, the panel lives in the new chat")
        # the bot's my_chat_member for the new supergroup handled before the migrate message
        a.migrate_wait = 0.5
        for upgrader, k in ((G1, 0), (ADM, 1)):
            a.store.set_role(OWNER, ADM, "admin")
            old_ = {"id": -4000010 - k, "type": "group", "title": TITLE + "-UP"}
            new_ = {"id": -1001000000010 - k, "type": "supergroup", "title": TITLE + "-UP"}
            a.store.allow_group(OWNER, old_["id"], "up")
            calls.clear()
            t = asyncio.create_task(feed(added(new_, upgrader)))
            await asyncio.sleep(0.05)
            await feed(gmsg(USR, old_, migrate_to=new_["id"]))
            await t
            check(a.store.group(new_["id"]) is not None and not of_type(LeaveChat)
                  and not a.store.is_pending_group(new_["id"]) and not to(upgrader),
                  f"upgraded to a supergroup by {'staff' if k else 'a member'}, bot update first: "
                  "the bot stays, nothing pending, no Allow message")
        a.migrate_wait = 0.05

        # ----- the panel's Groups view -----
        datas = []
        for data in ("adm:v:gr", f"adm:gc:{GA['id']}", f"adm:gx:{GA['id']}", f"adm:gc:{GNEW['id']}"):
            calls.clear()
            await feed(cb(OWNER, data, message_id=a.admin.panels[OWNER]))
            for c in to(OWNER):
                check(len(c.text or "") <= 4096, f"panel {data}: text within 4096")
                if c.reply_markup is not None:
                    datas += [b_.callback_data for row in c.reply_markup.inline_keyboard for b_ in row
                              if b_.callback_data]
        check(datas and all(len(d.encode()) <= 64 for d in datas) and any(f"{GA['id']}" in d for d in datas),
              f"every Groups button is at most 64 bytes with 14-character group ids ({len(datas)})")
        calls.clear()
        await feed(msg(MGR, "/admin"))
        await feed(cb(MGR, "adm:v:gr", message_id=a.admin.panels[MGR]))
        await feed(cb(MGR, f"adm:gp:{GA['id']}:1", message_id=a.admin.panels[MGR]))
        check(not a.store.group(GA["id"])["paused"] and not any("adm:ge:" in (b_.callback_data or "")
              for c in to(MGR) if c.reply_markup for row in c.reply_markup.inline_keyboard for b_ in row),
              "a manager can't see or press the Groups view")
        await feed(msg(ADM, "/admin"))
        await feed(cb(ADM, "adm:v:gr", message_id=a.admin.panels[ADM]))
        a.store.set_role(OWNER, ADM, "manager")
        calls.clear()
        await feed(cb(ADM, f"adm:gp:{GA['id']}:1", message_id=a.admin.panels[ADM]))
        check(not a.store.group(GA["id"])["paused"] and any("no longer have access" in x for x in alerts()),
              "a demoted admin's Groups button is refused")
        calls.clear()
        await feed(cb(OWNER, f"adm:gk:{GB['id']}", message_id=a.admin.panels[OWNER]))
        check(a.store.group(GB["id"]) is None and any(isinstance(c, LeaveChat) and c.chat_id == GB["id"] for c in calls),
              "Remove: the group goes and the bot leaves it")
        me_flags["can_read_all_group_messages"] = True
        await feed(added(GA, OWNER, "administrator", "member"))
        check(a.store.group(GA["id"])["can_read"] is None,
              "demoted to member: can_read unknown, even with privacy mode off now (getMe is today's setting)")
        calls.clear()
        await feed(gmsg(USR, GA, "/start", thread=T))
        check(said(GA["id"], "Reply to this message with your") and not said(GA["id"], "here — I'll answer"),
              "can_read unknown: the group welcome asks for the .ipa as a reply")
        await feed(added(GA, OWNER, "member", "member"))
        check(a.store.group(GA["id"])["can_read"] is None, "privacy off now, but the bot didn't join now: unknown")
        await feed(added(GA, OWNER, "left", "member"))
        check(a.store.group(GA["id"])["can_read"] is True, "re-added while privacy mode is off: can_read on")
        me_flags.clear()
        await feed(added(GA, OWNER, "left", "member"))
        check(a.store.group(GA["id"])["can_read"] is False, "re-added with privacy mode on: can_read off")
        await feed(added(GA, OWNER, "member", "administrator"))
        check(a.store.group(GA["id"])["can_read"] is True, "promoted to admin: can_read on")
        calls.clear()
        await feed(gmsg(USR, GA, "/start", thread=T))
        check(said(GA["id"], "Send an <code>.ipa</code> here") and not said(GA["id"], "Reply to this message with your"),
              "can_read on: the group welcome says to send the .ipa here")
        # added (pending) with privacy mode on, privacy turned off, then Allow: still privacy mode there
        GP = {"id": -1001000000005, "type": "supergroup", "title": TITLE + "-P"}
        members[(GP["id"], BOT_ID)] = "member"
        calls.clear()
        await feed(added(GP, OWNER))
        me_flags["can_read_all_group_messages"] = True
        await feed(cb(OWNER, f"adm:ga:{GP['id']}", message_id=a.admin.panels[OWNER]))
        await wait_for(lambda: not a.tasks, tries=40)
        me_flags.clear()
        check(a.store.group(GP["id"]) is not None and a.store.group(GP["id"])["can_read"] is False,
              "joined with privacy mode on, privacy off before Allow: can_read stays off")
        # Ignore: the bot leaves the group too
        GI = {"id": -1001000000006, "type": "supergroup", "title": TITLE + "-I"}
        calls.clear()
        await feed(added(GI, OWNER))
        offer = [c for c in to(OWNER) if isinstance(c, SendMessage) and c.reply_markup is not None]
        calls.clear()
        await feed(cb(OWNER, f"adm:gi:{GI['id']}", message_id=sent_ids[id(offer[-1])]))
        check(not a.store.is_pending_group(GI["id"]) and a.store.group(GI["id"]) is None
              and any(isinstance(c, LeaveChat) and c.chat_id == GI["id"] for c in calls)
              and any("left the group" in (c.text or "") for c in to(OWNER)),
              "Ignore on 'You added me': not pending any more, and the bot leaves the group (and says so)")
        GI2 = {"id": -1001000000007, "type": "supergroup", "title": TITLE + "-I2"}
        await feed(added(GI2, OWNER))
        calls.clear()
        await feed(cb(OWNER, f"adm:gi:{GI2['id']}", message_id=a.admin.panels[OWNER]))
        check(any(isinstance(c, LeaveChat) and c.chat_id == GI2["id"] for c in calls),
              "Ignore in the panel's Groups view: the bot leaves too")
        await feed(added(GA, OWNER, "administrator", "left"))
        check(a.store.group(GA["id"])["gone"] is True, "removed from a group: the entry stays, marked gone")
    finally:
        group_clock[0] = None
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = logs.getvalue()
    check(NAME not in out and TITLE not in out and TEXT not in out and "FILEID-SECRET" not in out
          and "Hello" not in out and "LIBMARK" not in out and "PSETMARK" not in out,
          f"groups: no names, titles, texts or file ids in the logs ({len(out.splitlines())} lines)")


asyncio.run(main())
