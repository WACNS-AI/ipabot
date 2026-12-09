"""Private Telegram bot that queues .ipa patch jobs for the worker.

It talks only to the local Bot API server (long polling, no webhook, no open
port). It never runs the patching tool itself.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, TelegramObject)

from bot import janitor
from bot.config import MB, Config
from common import jobqueue as jq
from common import options as opt

log = logging.getLogger("bot")

INJECT_EXTS = (".deb", ".dylib", ".zip")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._+\-]")


@dataclass
class Session:
    job_id: Optional[str] = None
    awaiting: Optional[str] = None  # an option key from opt.VALUES, or "icon"


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.sessions: dict[int, Session] = {}
        self.tracked: set[str] = set()
        api = TelegramAPIServer.from_base(cfg.bot_api_url, is_local=True)
        self.bot = Bot(token=cfg.token, session=AiohttpSession(api=api))
        self.dp = Dispatcher()
        self._register()

    # ---------- helpers ----------

    def session(self, user_id: int) -> Session:
        return self.sessions.setdefault(user_id, Session())

    def staging_job(self, user_id: int) -> Optional[jq.Job]:
        s = self.session(user_id)
        if not s.job_id:
            return None
        job = jq.load(self.cfg.jobs_dir, s.job_id)
        if job is None or job.state != jq.STAGING:
            s.job_id, s.awaiting = None, None
            return None
        return job

    def user_active_job(self, user_id: int) -> Optional[jq.Job]:
        for job in jq.active_jobs(self.cfg.jobs_dir):
            if job.spec.get("user_id") == user_id:
                return job
        return None

    def limits_text(self) -> str:
        c = self.cfg
        return (f"Limits: upload {c.max_upload // MB} MB per file, unpacked app "
                f"{c.max_unpacked // MB} MB, {c.job_timeout // 60} min per job, "
                f"{c.max_queue} jobs in the queue, one job per user.")

    def disk_ok(self) -> bool:
        return janitor.free_bytes(self.cfg.jobs_dir) >= self.cfg.min_free_disk

    async def fetch(self, file_id: str, dest: str) -> None:
        """Have the local Bot API server download the file, then move it into the job."""
        f = await self.bot.get_file(file_id, request_timeout=1800)
        src = os.path.realpath(f.file_path or "")
        if not src.startswith(self.cfg.bot_api_dir + os.sep) or not os.path.isfile(src):
            raise RuntimeError("the Bot API server returned an unexpected file location")
        await asyncio.to_thread(shutil.move, src, dest)

    @staticmethod
    def safe_name(name: str) -> str:
        name = SAFE_NAME.sub("_", os.path.basename(name or "file")).lstrip(".")
        return name[-100:] or "file"

    @staticmethod
    async def edit(msg: Message, text: str, **kw) -> None:
        try:
            await msg.edit_text(text, **kw)
        except TelegramBadRequest:
            pass

    # ---------- keyboards ----------

    @staticmethod
    def kb_collect() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Patch", callback_data="menu"),
            InlineKeyboardButton(text="Cancel", callback_data="cancel"),
        ]])

    @staticmethod
    def kb_options(job: jq.Job) -> InlineKeyboardMarkup:
        o = job.spec.get("options") or {}
        rows = []
        for key, (_, label) in opt.TOGGLES.items():
            mark = "✅" if o.get(key) else "▫️"
            rows.append([InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"t:{key}")])
        vals = [InlineKeyboardButton(text=f"Set {label}", callback_data=f"v:{key}")
                for key, (_, label) in opt.VALUES.items()]
        rows += [vals[:2], vals[2:]]
        rows.append([InlineKeyboardButton(text="Set icon", callback_data="icon")])
        rows.append([InlineKeyboardButton(text="▶️ Start", callback_data="go"),
                     InlineKeyboardButton(text="Cancel", callback_data="cancel")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def options_text(self, job: jq.Job) -> str:
        s = job.spec
        files = ", ".join(s.get("files") or []) or "none"
        cyans = ", ".join(s.get("cyan") or []) or "none"
        return (f"App: {s.get('ipa_name')}\nInject: {files}\n.cyan: {cyans}\n"
                f"Icon: {'yes' if s.get('icon') else 'no'}\n\n"
                f"Changes:\n{opt.describe(s.get('options') or {})}\n\n"
                "Choose options, then press Start.")

    # ---------- handlers ----------

    def _register(self) -> None:
        dp = self.dp
        dp.update.outer_middleware(self.allow_list)
        dp.message.register(self.cmd_start, CommandStart())
        dp.message.register(self.cmd_help, Command("help"))
        dp.message.register(self.cmd_status, Command("status"))
        dp.message.register(self.cmd_cancel, Command("cancel"))
        dp.message.register(self.on_document, F.document)
        dp.message.register(self.on_photo, F.photo)
        dp.message.register(self.on_text, F.text)
        dp.callback_query.register(self.on_button)

    async def allow_list(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                         event: TelegramObject, data: dict) -> Any:
        user = data.get("event_from_user")
        if user is None or user.id not in self.cfg.allowed_user_ids:
            log.warning("ignored update from user id %s", getattr(user, "id", None))
            return None  # no reply at all
        return await handler(event, data)

    async def cmd_start(self, m: Message) -> None:
        await m.answer(
            "I patch iOS apps with cyan.\n\n"
            "1. Send an .ipa.\n"
            "2. Optionally send files to inject: .deb, .dylib, or a .zip holding "
            ".framework / .appex / .bundle folders, and .cyan option files.\n"
            "3. Press Patch, choose options, press Start.\n\n"
            "/status shows your job, /cancel stops it.\n\n"
            f"{self.limits_text()}\n\n"
            "Use this only on apps and tweaks you have the right to modify.")

    async def cmd_help(self, m: Message) -> None:
        await self.cmd_start(m)

    async def cmd_status(self, m: Message) -> None:
        uid = m.from_user.id
        free = janitor.free_bytes(self.cfg.jobs_dir) // (1024 * MB)
        active = self.user_active_job(uid)
        if active:
            if active.state == jq.QUEUED:
                pos = jq.queue_position(self.cfg.jobs_dir, active.id)
                text = f"Your job is queued (position {pos})."
            else:
                text = "Your job is being patched."
        elif self.staging_job(uid):
            text = "You have an app waiting for options. Press Patch, or send more files."
        else:
            text = "No job. Send an .ipa to start."
        await m.answer(f"{text}\nQueue: {len(jq.active_jobs(self.cfg.jobs_dir))} job(s). "
                       f"Free disk: {free} GB.")

    async def cmd_cancel(self, m: Message) -> None:
        await m.answer(self.cancel(m.from_user.id))

    def cancel(self, uid: int) -> str:
        s = self.session(uid)
        s.awaiting = None
        job = self.staging_job(uid)
        if job:
            job.delete()
            s.job_id = None
            return "Cancelled. Files deleted."
        active = self.user_active_job(uid)
        if active:
            active.request_cancel()
            return "Cancelling your job…"
        return "Nothing to cancel."

    async def on_document(self, m: Message) -> None:
        uid, doc = m.from_user.id, m.document
        name = doc.file_name or "file"
        low = name.lower()
        s = self.session(uid)

        if doc.file_size and doc.file_size > self.cfg.max_upload:
            await m.answer(f"Too big: the limit is {self.cfg.max_upload // MB} MB per file.")
            return
        if not self.disk_ok():
            await m.answer("The server is low on disk space, so I'm not taking new files right now.")
            return

        if s.awaiting == "icon" and low.endswith((".png", ".jpg", ".jpeg")):
            await self.save_icon(m, doc.file_id)
            return

        if low.endswith(".ipa"):
            if self.user_active_job(uid):
                await m.answer("You already have a job in progress. Wait for it, or /cancel it.")
                return
            old = self.staging_job(uid)
            if old:
                old.delete()
            job = jq.create(self.cfg.jobs_dir, uid, m.chat.id)
            s.job_id, s.awaiting = job.id, None
            note = await m.answer("Receiving the app…")
            try:
                await self.fetch(doc.file_id, job.p("in", "app.ipa"))
            except Exception as e:
                job.delete()
                s.job_id = None
                log.warning("ipa download failed: %s", type(e).__name__)
                await self.edit(note, "Couldn't receive that file. Try again.")
                return
            job.reload()
            job.spec.update(ipa="app.ipa", ipa_name=self.safe_name(name))
            job.save_spec()
            await self.edit(note, f"Got {self.safe_name(name)}. Send files to inject, or press Patch.",
                            reply_markup=self.kb_collect())
            return

        if not (low.endswith(INJECT_EXTS) or low.endswith(".cyan")):
            await m.answer("I accept .ipa, .deb, .dylib, .zip (frameworks/extensions/bundles) and .cyan files.")
            return
        job = self.staging_job(uid)
        if job is None:
            await m.answer("Send the .ipa first.")
            return
        spec = job.spec
        kind = "cyan" if low.endswith(".cyan") else "files"
        if len(spec["files"]) + len(spec["cyan"]) >= self.cfg.max_files:
            await m.answer(f"At most {self.cfg.max_files} extra files per job.")
            return
        safe = self.safe_name(name)
        if safe == "app.ipa" or safe in spec["files"] or safe in spec["cyan"] or safe == spec.get("icon"):
            await m.answer(f"{safe} is already added.")
            return
        note = await m.answer(f"Receiving {safe}…")
        try:
            await self.fetch(doc.file_id, job.p("in", safe))
        except Exception as e:
            log.warning("file download failed: %s", type(e).__name__)
            await self.edit(note, "Couldn't receive that file. Try again.")
            return
        job.reload()
        job.spec[kind].append(safe)
        job.save_spec()
        await self.edit(note, f"Added {safe}. Send more, or press Patch.", reply_markup=self.kb_collect())

    async def on_photo(self, m: Message) -> None:
        if self.session(m.from_user.id).awaiting != "icon":
            await m.answer("To change the icon, press Patch → Set icon first.")
            return
        await self.save_icon(m, m.photo[-1].file_id)

    async def save_icon(self, m: Message, file_id: str) -> None:
        uid = m.from_user.id
        job = self.staging_job(uid)
        if job is None:
            await m.answer("Send the .ipa first.")
            return
        try:
            await self.fetch(file_id, job.p("in", "icon.png"))
        except Exception as e:
            log.warning("icon download failed: %s", type(e).__name__)
            await m.answer("Couldn't receive the icon. Try again.")
            return
        job.reload()
        job.spec["icon"] = "icon.png"
        job.save_spec()
        self.session(uid).awaiting = None
        await m.answer(self.options_text(job), reply_markup=self.kb_options(job))

    async def on_text(self, m: Message) -> None:
        uid = m.from_user.id
        s = self.session(uid)
        key = s.awaiting
        if key not in opt.VALUES:
            await m.answer("Send an .ipa to start, or /start for help.")
            return
        job = self.staging_job(uid)
        if job is None:
            s.awaiting = None
            await m.answer("Send the .ipa first.")
            return
        value = opt.validate_value(key, m.text or "")
        if value is None:
            await m.answer(f"That {opt.VALUES[key][1]} isn't valid. Try again, or /cancel.")
            return
        job.spec.setdefault("options", {})[key] = value
        job.save_spec()
        s.awaiting = None
        await m.answer(self.options_text(job), reply_markup=self.kb_options(job))

    async def on_button(self, q: CallbackQuery) -> None:
        uid, data = q.from_user.id, q.data or ""
        s = self.session(uid)
        if data == "cancel":
            await q.answer()
            await self.edit(q.message, self.cancel(uid))
            return
        job = self.staging_job(uid)
        if job is None:
            await q.answer("This is no longer active. Send an .ipa to start.", show_alert=True)
            return
        if data == "menu":
            await q.answer()
            await self.edit(q.message, self.options_text(job), reply_markup=self.kb_options(job))
        elif data.startswith("t:") and data[2:] in opt.TOGGLES:
            o = job.spec.setdefault("options", {})
            key = data[2:]
            o[key] = not o.get(key)
            job.save_spec()
            await q.answer()
            await self.edit(q.message, self.options_text(job), reply_markup=self.kb_options(job))
        elif data.startswith("v:") and data[2:] in opt.VALUES:
            s.awaiting = data[2:]
            await q.answer()
            await q.message.answer(f"Send the new {opt.VALUES[s.awaiting][1]}.")
        elif data == "icon":
            s.awaiting = "icon"
            await q.answer()
            await q.message.answer("Send the icon as a photo or a .png file.")
        elif data == "go":
            await q.answer()
            await self.enqueue(q.message, uid, job)
        else:
            await q.answer()

    async def enqueue(self, msg: Message, uid: int, job: jq.Job) -> None:
        if self.user_active_job(uid):
            await msg.answer("You already have a job in progress.")
            return
        if len(jq.active_jobs(self.cfg.jobs_dir)) >= self.cfg.max_queue:
            await msg.answer("The queue is full. Try again in a few minutes.")
            return
        if not self.disk_ok():
            await msg.answer("The server is low on disk space, so I can't start a job right now.")
            return
        job.spec["options"] = opt.clean_options(job.spec.get("options") or {})
        job.save_spec()
        job.set_status(jq.QUEUED)
        self.session(uid).job_id = None
        self.session(uid).awaiting = None
        await self.edit(msg, self.options_text(job).rsplit("\n\n", 1)[0])
        status = await msg.answer("Queued.")
        self.track(job.id, status)

    # ---------- job tracking ----------

    def track(self, job_id: str, status_msg: Optional[Message], chat_id: Optional[int] = None) -> None:
        if job_id in self.tracked:
            return
        self.tracked.add(job_id)
        task = asyncio.create_task(self._track(job_id, status_msg, chat_id))
        task.add_done_callback(lambda _t: self.tracked.discard(job_id))

    async def _track(self, job_id: str, status_msg: Optional[Message], chat_id: Optional[int]) -> None:
        last = None
        give_up = time.time() + self.cfg.job_ttl + self.cfg.job_timeout + 600

        async def say(text: str) -> None:
            nonlocal status_msg
            if status_msg is not None:
                await self.edit(status_msg, text)
            elif chat_id is not None:
                status_msg = await self.bot.send_message(chat_id, text)

        while time.time() < give_up:
            job = jq.load(self.cfg.jobs_dir, job_id)
            if job is None:
                return
            chat = job.spec.get("chat_id")
            state = job.state
            if state == jq.QUEUED:
                text = f"Queued (position {jq.queue_position(self.cfg.jobs_dir, job_id)})."
                if text != last:
                    await say(text)
                    last = text
            elif state == jq.RUNNING and last != "running":
                await say("Patching…")
                last = "running"
            elif state == jq.DONE:
                await say("Uploading…")
                try:
                    stem = os.path.splitext(job.spec.get("ipa_name") or "app")[0]
                    await self.bot.send_document(
                        chat, FSInputFile(job.p("out", "patched.ipa"), filename=f"{stem}-patched.ipa"),
                        request_timeout=1800)
                    await say("Done.")
                except Exception as e:
                    log.warning("upload failed: %s", type(e).__name__)
                    await say("Patched, but sending the file failed. Try a smaller app or try again.")
                job.delete()
                return
            elif state == jq.FAILED:
                tail = "\n".join(job.status.get("log") or [])[-3000:]
                text = f"Failed: {html.escape(job.status.get('error', 'unknown error'))}"
                if tail:
                    text += f"\n<pre>{html.escape(tail)}</pre>"
                await say("Failed.")
                await self.bot.send_message(chat, text, parse_mode="HTML")
                job.delete()
                return
            elif state == jq.CANCELLED or (state == jq.QUEUED and job.cancel_requested()):
                await say("Cancelled. Files deleted.")
                job.delete()
                return
            await asyncio.sleep(3)

    # ---------- background ----------

    async def janitor_loop(self) -> None:
        while True:
            try:
                n1 = await asyncio.to_thread(janitor.sweep_jobs, self.cfg.jobs_dir,
                                             self.cfg.job_ttl, self.cfg.job_timeout)
                n2 = await asyncio.to_thread(janitor.sweep_bot_api_cache, self.cfg.bot_api_dir,
                                             self.cfg.job_ttl)
                if n1 or n2:
                    log.info("janitor removed %d job folder(s), %d cached file(s)", n1, n2)
            except Exception:
                log.exception("janitor failed")
            await asyncio.sleep(300)

    async def run(self) -> None:
        os.makedirs(self.cfg.jobs_dir, exist_ok=True)
        for job in jq.all_jobs(self.cfg.jobs_dir):
            if job.state == jq.STAGING:
                job.delete()  # sessions do not survive a restart
            elif job.state in (jq.QUEUED, jq.RUNNING, jq.DONE, jq.FAILED, jq.CANCELLED):
                self.track(job.id, None, job.spec.get("chat_id"))
        asyncio.create_task(self.janitor_loop())
        await self.bot.delete_webhook(drop_pending_updates=False)
        await self.dp.start_polling(self.bot, allowed_updates=["message", "callback_query"])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    cfg = Config.from_env()
    log.info("starting; %d allowed user(s)", len(cfg.allowed_user_ids))
    asyncio.run(App(cfg).run())


if __name__ == "__main__":
    main()
