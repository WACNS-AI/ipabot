"""Smoke test for bot/main.py with a fake Bot API session (no network)."""
import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, sys.argv[1])

from aiogram.client.session.base import BaseSession
from aiogram.methods import (AnswerCallbackQuery, EditMessageText, GetFile, SendDocument,
                             SendMessage)
from aiogram.types import File, Message, Update

from common import jobqueue as jq

TMP = tempfile.mkdtemp()
BOTAPI = os.path.join(TMP, "botapi")
JOBS = os.path.join(TMP, "jobs")
os.makedirs(os.path.join(BOTAPI, "tok", "documents"))
os.makedirs(JOBS)
os.environ.update(TELEGRAM_BOT_TOKEN="123:FAKE", ALLOWED_USER_IDS="111", BOT_API_DIR=BOTAPI,
                  JOBS_DIR=JOBS, MIN_FREE_DISK_GB="0")

from bot.config import Config  # noqa: E402
from bot.main import App  # noqa: E402

calls = []
next_file = {"path": None}
mid = [100]


class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append(method)
        if isinstance(method, (SendMessage, SendDocument, EditMessageText)):
            mid[0] += 1
            return Message.model_validate({"message_id": mid[0], "date": int(time.time()),
                                           "chat": {"id": 111, "type": "private"},
                                           "text": getattr(method, "text", "") or ""}).as_(bot)
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="u", file_path=next_file["path"])
        return True

    async def stream_content(self, *a, **k):
        if False:
            yield b""

    async def close(self):
        pass


def msg(uid, text=None, document=None, n=[0]):
    n[0] += 1
    m = {"message_id": n[0], "date": int(time.time()), "chat": {"id": uid, "type": "private"},
         "from": {"id": uid, "is_bot": False, "first_name": "u"}}
    if text is not None:
        m["text"] = text
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if document:
        m["document"] = document
    return Update.model_validate({"update_id": n[0], "message": m})


def cb(uid, data, n=[1000]):
    n[0] += 1
    return Update.model_validate({"update_id": n[0], "callback_query": {
        "id": str(n[0]), "chat_instance": "c", "data": data,
        "from": {"id": uid, "is_bot": False, "first_name": "u"},
        "message": {"message_id": 5, "date": int(time.time()), "chat": {"id": uid, "type": "private"},
                    "text": "x"}}})


def doc(name, size=1000):
    return {"file_id": name, "file_unique_id": name, "file_name": name, "file_size": size}


def texts():
    return [getattr(c, "text", None) for c in calls if isinstance(c, (SendMessage, EditMessageText))]


def cached(name, content=b"x"):
    p = os.path.join(BOTAPI, "tok", "documents", name)
    with open(p, "wb") as f:
        f.write(content)
    next_file["path"] = p
    return p


async def main():
    app = App(Config.from_env())
    app.bot.session = FakeSession()
    feed = lambda u: app.dp.feed_update(app.bot, u)
    ok = True

    def check(cond, what):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + what)
        ok &= bool(cond)

    calls.clear()
    await feed(msg(999, "/start"))
    await feed(cb(999, "go"))
    check(calls == [], "stranger gets no reply to messages or buttons")

    await feed(msg(111, "/start"))
    check(any("I patch iOS apps" in (t or "") for t in texts()), "/start answers the owner")

    calls.clear()
    await feed(msg(111, document=doc("big.ipa", 5 * 1024**3)))
    check(any("Too big" in (t or "") for t in texts()), "oversized upload refused")

    p = cached("file_0.ipa", b"PK fake ipa")
    await feed(msg(111, document=doc("My App.ipa")))
    jobs = jq.all_jobs(JOBS)
    check(len(jobs) == 1 and jobs[0].spec["ipa"] == "app.ipa", "ipa creates a staging job")
    check(os.path.isfile(jobs[0].p("in", "app.ipa")) and not os.path.exists(p),
          "ipa moved out of the Bot API cache into the job")
    job = jobs[0]

    calls.clear()
    await feed(msg(111, document=doc("notes.txt")))
    check(any("I accept" in (t or "") for t in texts()), "unsupported type refused")

    cached("file_1.dylib")
    await feed(msg(111, document=doc("../../evil name.dylib")))
    job.reload()
    check(job.spec["files"] == ["evil_name.dylib"], "file name sanitised: %s" % job.spec["files"])

    next_file["path"] = "/etc/passwd"
    calls.clear()
    await feed(msg(111, document=doc("x.deb")))
    check(any("Couldn't receive" in (t or "") for t in texts()), "file path outside Bot API dir refused")

    await feed(cb(111, "menu"))
    await feed(cb(111, "t:fakesign"))
    await feed(cb(111, "v:name"))
    calls.clear()
    await feed(msg(111, "-o /etc"))
    check(any("isn't valid" in (t or "") for t in texts()), "bad name rejected")
    await feed(msg(111, "Hello"))
    await feed(cb(111, "go"))
    job.reload()
    check(job.state == jq.QUEUED and job.spec["options"] == {"fakesign": True, "name": "Hello"},
          f"job queued with options {job.spec['options']}")

    calls.clear()
    await feed(msg(111, document=doc("Other.ipa")))
    check(any("already have a job" in (t or "") for t in texts()), "one job per user")

    # Pretend the worker finished.
    with open(job.p("out", "patched.ipa"), "wb") as f:
        f.write(b"patched")
    job.set_status(jq.DONE, result="out/patched.ipa")
    for _ in range(20):
        await asyncio.sleep(0.5)
        if not os.path.exists(job.path):
            break
    sent = [c for c in calls if isinstance(c, SendDocument)]
    check(len(sent) == 1 and sent[0].document.filename == "My_App-patched.ipa", "result sent back")
    check(not os.path.exists(job.path), "job folder deleted after sending")

    # Failure path shows the log tail.
    j2 = jq.create(JOBS, 111, 111)
    j2.set_status(jq.FAILED, error="the patching tool failed", log=["[!] <boom>"])
    app.track(j2.id, None, 111)
    calls.clear()
    for _ in range(20):
        await asyncio.sleep(0.5)
        if not os.path.exists(j2.path):
            break
    check(any("&lt;boom&gt;" in (t or "") for t in texts()), "error shows escaped log tail")

    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)


asyncio.run(main())
