"""Private Telegram bot that queues .ipa patch jobs for the worker.

It talks only to the local Bot API server (long polling, no webhook, no open
port). It never runs the patching tool itself.

Each job has one live panel message (its id is kept in spec["panel"]). Buttons
carry '<tag>:<verb>[:<a>[:<b>]]' (see bot/ui.py); the tag binds a button to one
job, and the job must belong to the person pressing it. All texts and keyboards
come from bot/ui.py.

Concurrency: every read-modify-write of a job and every panel render runs under
that user's asyncio.Lock. The lock is never held across a download, the app-info
thread or send_document. A global enqueue lock makes the queue checks and the
switch to QUEUED one step.

Shortcuts: a document that replies to an .ipa in the chat starts a job from that .ipa (no
re-upload) and adds the document to it. Each queued job leaves a "recipe" (Telegram file ids of
its .ipa and add-ons, plus its options) in <jobs>/.recipes/<uid>.json; the Patch again button on
the last Done/Failed panel re-fetches those files into a new staging job. File ids are
capabilities: they live in job.json, the recipe and the tweak library only, never in a log line
or a notice.

Tweak library: the 💾 button next to an add-on keeps its file id in <jobs>/.library/<uid>.json
(at most 20 items, never swept); 📚 Library on Home adds one to the job by re-fetching it.
Adding a .deb, .dylib or .zip turns Thin to arm64 on unless the user set Thin by hand in this
job (spec["touched"] lists the option keys changed by button). Each library item has a command
name (cmd); a text made only of commands (common/commands.py) adds those library items and
options to the staging job, or, as a reply to an .ipa, starts a job from it and queues it at once
(run_commands). A finished job's out/thumb.jpg,
when the worker made one, goes with the document as its thumbnail.

Presets: ⭐ Save as preset (Options) keeps the job's options and its add-ons that are in the library
(by library item id; never a file id) in <jobs>/.presets/<uid>.json, at most 10, and remembers the
app's bundle id. A new .ipa panel (upload, forward, reply to start) gets the preset remembered for
its bundle id, else the default preset, applied at once; each preset's cmd works in command
messages like a library command. Library and preset commands share one namespace.

Access (bot/access.py, the control panel in bot/admin.py): the outer middleware decides who may
use the bot before any handler runs (so before any download). Owners (ALLOWED_USER_IDS) always
pass. Features and per-tier limits are checked again on every path that adds something to a job
and once more in start_job, under the enqueue lock, when a job is queued.

Progress is cosmetic: the .ipa download percentage comes from the size of the
Bot API server's partial file, the upload shows elapsed time. Neither side task
ever logs or shows a path under the Bot API dir (its folder name is the token),
and neither can fail a job.
"""

from __future__ import annotations

import asyncio
import contextvars
import errno
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import SendDocument
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery, ChatMemberUpdated, FSInputFile,
                           InlineKeyboardMarkup, Message, ReactionTypeEmoji, ReplyParameters,
                           TelegramObject, Update)

from bot import access, admin, admin_ui, appinfo, janitor, ui
from bot.config import MB, Config
from common import commands as cmds
from common import jobqueue as jq
from common import options as opt
from common import plistcheck

log = logging.getLogger("bot")

INJECT_EXTS = (".deb", ".dylib", ".zip")
ADDON_EXTS = INJECT_EXTS + (".cyan", ".plist", ".entitlements")  # what a reply to an .ipa may carry
IMAGE_EXTS = (".png", ".jpg", ".jpeg")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._+\-]")
GB = 1024 * MB

# Fixed names inside in/ for the single-file add-ons (the user's file name is never a path).
FIXED = {"icon": "icon.png", "plist": "merge.plist", "entitlements": "app.entitlements"}
RESERVED = frozenset(["app.ipa", *FIXED.values()])
CODE_OF = {"icon": "k", "plist": "l", "entitlements": "x"}
KEY_OF = {v: k for k, v in CODE_OF.items()}
KEYS_FIELD = {"plist": "plist_keys", "entitlements": "ent_keys"}
KIND_LABEL = {".deb": "tweak", ".dylib": "dylib", ".zip": "bundle zip", ".cyan": "options file"}
PAGES = {"h": "home", "o": "opts", "a": "adv", "d": "details", "f": "files", "b": "library",
         "s": "presets"}
STAGING_PAGES = ("home", "opts", "adv", "details", "files", "library", "presets", "prompt", "rename",
                 "preset_name", "preset_rename")
PROMPT_VIEWS = ("prompt", "rename", "preset_name", "preset_rename")  # shown only while awaiting
RENAME = "c"                              # Session.awaiting code of the library rename prompt
PRESET_NAME = ui.PRESET_PROMPT            # Session.awaiting code of the preset name prompt
PRESET_RENAME = "pr"                      # Session.awaiting code of the preset command rename prompt
GONE = ("message to edit not found", "message can't be edited", "message_id_invalid",
        "message not found")
COMMANDS = (("start", "How it works and the limits"), ("status", "Bring your panel down here"),
            ("cancel", "Stop and delete your job"), ("help", "How it works and the limits"),
            ("library", "Your saved tweaks and their commands"))
STAFF_COMMANDS = (("admin", "Control panel"),)
DENY_REPLY_EVERY = 600        # a refused user gets the 'why' message at most this often (s)
DENY_LOG_EVERY = 3600         # one INFO line per refused user at most this often (s)
OVER_UPLOAD_ALERT = "⚠️ A file in this job is over your upload limit."
FLOW_DECISIONS = (access.TERMS, access.REQUEST, access.PENDING, access.NEED_MEMBER)
APPINFO_TIMEOUT = 10
COMMANDS_WAIT_SEC = 20 * 60   # a command message that starts a job waits this long for its files
MAX_PROBLEMS = 3              # distinct 'can't add' notices a command message shows
RECIPES = janitor.RECIPES                 # <jobs>/.recipes/<uid>.json, one per user (the latest)
RECIPE_TTL = janitor.RECIPE_TTL           # 7 days
RECIPE_KINDS = ("files", "cyan", "icon", "plist", "entitlements")
RECIPE_MAX_BYTES = 256 * 1024
LIBRARY = janitor.LIBRARY                 # <jobs>/.library/<uid>.json: the user's saved tweaks
LIBRARY_MAX = 20                          # items per user
LIBRARY_KINDS = ("files", "cyan")
LIBRARY_MAX_BYTES = 64 * 1024
THUMB_MAX_BYTES = 200 * 1024              # the worker's out/thumb.jpg (Telegram's own limit)
PRESETS = janitor.PRESETS                 # <jobs>/.presets/<uid>.json: the user's option presets
PRESETS_MAX = ui.MAX_PRESETS              # presets per user
PRESETS_MAX_BYTES = 64 * 1024
PRESET_BUNDLES_MAX = 50                   # bundle ids one preset is remembered for
# Per-app values: never saved in a preset and never replaced when one is applied (a default
# preset must not rename every app or give it another app's bundle id).
APP_KEYS = ("name", "version", "bundle_id")
BUNDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,154}")
# Groups (README, Groups). Telegram allows about 20 messages a minute in one group: every call
# that writes into a group waits for its slot, GROUP_GAP s after the previous one; progress edits
# there are dropped unless the slot is free and GROUP_PROGRESS s have passed for that job.
GROUP_TYPES = ("group", "supergroup")
GROUP_GAP = 3.5
GROUP_PROGRESS = 10.0
LIMITED_METHODS = ("Send", "Edit", "Delete", "SetMessageReaction", "Copy", "Forward", "Pin", "Unpin")
ANON_NOTICE_EVERY = 600       # the 'turn off Remain anonymous' notice, at most this often per group (s)
GROUP_STARTS = ("start", "help")
# The commands the bot answers in a group (a bare '/rules' may be for another bot).
GROUP_COMMANDS = ("start", "help", "status", "cancel", "go", "library")
# A gate button ('acc:...') in a group that names someone else: a fixed answer, never a name looked
# up by the id in the button (that would turn the users registry into a lookup by id).
NOT_YOURS_ALERT = "🔒 This button isn't for you."
TERMS_MSGS_MAX = 500          # rights notices remembered (chat, message id) -> (user id, first name)
# The bot shows up in an unknown supergroup: a basic group being upgraded gets a new id, and its
# migrate service message may be handled after the my_chat_member update. Wait this long (s) and
# look again before leaving it or noting it as pending.
MIGRATE_WAIT = 5.0
# The callback query being handled in a group (on_button): answered early, before a panel edit
# waits for the group's next slot, so the spinner stops and an alert still arrives in time.
CB_ANSWER: contextvars.ContextVar = contextvars.ContextVar("cb_answer", default=None)


@dataclass
class Session:
    job_id: Optional[str] = None
    awaiting: Optional[tuple[str, str]] = None   # (job_id, prompt code n v b m k l x, or c: rename)
    renaming: Optional[str] = None               # library item (code c) or preset (code pr) id being renamed
    pending: dict = field(default_factory=dict)  # (job_id, name in in/) -> kind, while downloading
    view: str = "home"                           # last staging view shown


@dataclass
class Shown:
    view: str
    text: str
    at: float


class GroupHeld(TelegramRetryAfter):
    """App.limit refusing a call into a group that is already in a flood wait. Callers treat it as
    a flood wait but never hold the chat again for it (that would push the wait back on every tap)."""


class GroupBot(Bot):
    """A Bot whose every API call goes through App.limit (the per-group flood limiter).

    One choke point for everything sent into a group (panels, notices, documents, deletes), from
    any module; it does not depend on the session, so a test may swap the session freely."""
    limit: Optional[Callable[[Any, Callable[[], Awaitable[Any]]], Awaitable[Any]]] = None

    async def __call__(self, method, request_timeout=None):
        if self.limit is None:
            return await Bot.__call__(self, method, request_timeout)
        return await self.limit(method, lambda: Bot.__call__(self, method, request_timeout))


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.sessions: dict[int, Session] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.enqueue_lock = asyncio.Lock()
        self.tracked: set[str] = set()
        self.panels: dict[str, int] = {}       # job id -> panel message id (also in spec["panel"])
        self.shown: dict[str, Shown] = {}      # tracker throttle, per job
        self.confirming: set[str] = set()      # jobs showing the "Stop this job?" view
        self.poll = 3.0                        # tracker poll interval (s)
        self.wait_poll = 0.5                   # a starting command message's wait for files (s)
        self.final_tries = 5                   # attempts to show the delivery result on the panel
        self.min_edit = 3.0                    # at most one progress edit per job this often (s)
        self.dl_poll = 2.0                     # download progress: scan the Bot API temp dir this often (s)
        self.up_tick = 5.0                     # upload: re-render the elapsed time this often (s)
        self.downloads: dict[str, dict] = {}   # job id -> {"got": bytes, "total": bytes} while receiving
        self.upload_started: dict[str, float] = {}  # job id -> time.time() when send_document began
        self.edited: dict[str, float] = {}     # job id -> time.monotonic() of the last panel edit or send
        self.noticed: dict[str, float] = {}    # job id -> time.monotonic() a notice was put on the panel
        self.notice_keep = 8.0                 # side tasks leave a fresh notice alone this long (s)
        self.dl_claims: dict[str, tuple] = {}  # job id -> (name, inode) of the temp file its watcher follows
        # Where the local Bot API server writes files it is still downloading. Never log this path:
        # its folder name is the bot token.
        self.dl_dir = os.path.join(cfg.bot_api_dir, cfg.token, "temp")
        self.hold_until: dict[Any, float] = {}  # chat id -> end of a Telegram flood wait
        self.tasks: set[asyncio.Task] = set()  # Patch again restores running in the background
        self.restoring: set[str] = set()       # job ids a Patch again restore is still filling
        self.recorded: set[str] = set()        # finished job ids already counted in the stats
        self.denied_reply: dict[int, float] = {}  # uid -> time.monotonic() of the last 'why' message
        self.denied_log: dict[int, float] = {}    # uid -> time.monotonic() of the last refusal log line
        self.admitted: set[int] = set()           # non-owners the gate let through since start
        self.menu = COMMANDS                     # the command menu everyone with access gets
        # groups: the flood limiter (clock and sleep injectable for tests), progress throttle, notices
        self.group_gap = GROUP_GAP
        self.group_progress = GROUP_PROGRESS
        self.gclock: Callable[[], float] = time.monotonic
        self.gsleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
        self.next_slot: dict[int, float] = {}     # group chat id -> gclock() when its next call may start
        self.last_start: dict[int, float] = {}    # group chat id -> gclock() when its last call started
        self.group_calls: Optional[list] = None   # tests: (gclock(), method) of every call into a group
        self.gprogress: dict[str, float] = {}     # job id -> gclock() of its last progress edit in a group
        self.anon_noticed: dict[int, float] = {}  # group chat id -> time.monotonic() of the anon notice
        self.ghold: dict[int, float] = {}         # group chat id -> gclock() when its flood wait ends
        self.terms_msgs: dict[tuple, tuple] = {}  # (chat, message id) of a rights notice -> (uid, first name)
        self.joined_read: dict[int, Optional[bool]] = {}  # unknown group -> privacy off when the bot joined it
        self.migrate_wait = MIGRATE_WAIT
        self.me_name = ""                         # the bot's username (getMe, cached), for private links
        self.store = access.Store(cfg.state_dir, cfg.allowed_user_ids, access.Hard.from_config(cfg))
        api = TelegramAPIServer.from_base(cfg.bot_api_url, is_local=True)
        self.bot = GroupBot(token=cfg.token, session=AiohttpSession(api=api),
                            default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
        self.bot.limit = self.limit
        self.dp = Dispatcher()
        self.admin = admin.Admin(self)
        self._register()

    # ---------- small helpers ----------

    def session(self, user_id: int) -> Session:
        return self.sessions.setdefault(user_id, Session())

    def lock(self, user_id) -> asyncio.Lock:
        return self.locks.setdefault(user_id, asyncio.Lock())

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

    def user_job(self, user_id: int) -> Optional[jq.Job]:
        return self.staging_job(user_id) or self.user_active_job(user_id)

    def limits(self, uid=None, chat=None) -> dict:
        """The limits ui shows: the env's, or with uid that user's own (upload, add-ons, queue)."""
        c = self.cfg
        d = {"max_upload_mb": c.max_upload // MB, "max_unpacked_mb": c.max_unpacked // MB,
             "timeout_min": max(1, -(-c.job_timeout // 60)), "max_files": c.max_files,
             "max_queue": c.max_queue, "ttl_min": max(1, c.job_ttl // 60)}
        if isinstance(uid, int) and not self.store.is_staff(uid):
            L = self.lim(uid, chat)
            d.update(max_upload_mb=max(1, L.upload // MB), max_files=L.addons, max_queue=L.queue)
        return d

    # ----- access -----

    @staticmethod
    def group_of(chat) -> Optional[int]:
        """chat when it is a group (negative id), else None: what the Store's chat_id gets."""
        return chat if access.is_group_chat(chat) else None

    @staticmethod
    def chat_of(job: Optional[jq.Job]) -> Any:
        return job.spec.get("chat_id") if job is not None else None

    def lim(self, uid, chat=None) -> access.Limits:
        """uid's limits (staff and owners: the env's); chat: where they use the bot."""
        g = self.group_of(chat)
        return self.store.limits(uid, g) if g is not None else self.store.limits(uid)

    def features_of(self, uid, chat=None) -> Optional[frozenset]:
        """What ui.Ctx.features gets: None (every feature) for owners in private, else the allowed
        codes (in a group: never the private-only ones)."""
        g = self.group_of(chat)
        if not isinstance(uid, int):
            return None
        if g is not None:
            return self.store.allowed_features(uid, g)
        if self.store.is_owner(uid):
            return None
        return self.store.allowed_features(uid)

    def feature_ok(self, uid, code: str, chat=None) -> bool:
        g = self.group_of(chat)
        return self.store.feature_ok(uid, code, g) if g is not None else self.store.feature_ok(uid, code)

    def refused_features(self, uid, codes, chat=None) -> Optional[ui.Html]:
        """The 'not available to you' notice for the codes uid may not use, or None. In a group a
        private-only feature gets 'Open me in private for that' instead."""
        if not isinstance(uid, int):
            return None
        codes = set(codes)
        if self.group_of(chat) is not None and codes & access.PRIVATE_ONLY:
            return ui.notice("private_only", bot=self.me_name)
        missing = [c for c in access.FEATURE_CODES if c in codes and not self.feature_ok(uid, c, chat)]
        return ui.notice("feature_off", features=missing) if missing else None

    def refused_alert(self, uid, codes, chat=None) -> Optional[str]:
        """The same as a plain callback alert, or None."""
        if not isinstance(uid, int):
            return None
        codes = set(codes)
        if self.group_of(chat) is not None and codes & access.PRIVATE_ONLY:
            return ui.PRIVATE_ONLY_ALERT
        missing = [c for c in access.FEATURE_CODES if c in codes and not self.feature_ok(uid, c, chat)]
        return ui.refusal_alert("feature_off", features=missing) if missing else None

    def addon_limit(self, uid, chat=None) -> int:
        return self.lim(uid, chat).addons if isinstance(uid, int) else self.cfg.max_files

    def free_gb(self) -> int:
        return janitor.free_bytes(self.cfg.jobs_dir) // GB

    def disk_ok(self) -> bool:
        return janitor.free_bytes(self.cfg.jobs_dir) >= self.cfg.min_free_disk

    @staticmethod
    def safe_in_name(name) -> bool:
        """The worker's in_file rules: a plain name inside in/."""
        return (isinstance(name, str) and bool(name) and "/" not in name and "\\" not in name
                and not name.startswith("."))

    @staticmethod
    def safe_name(name: str) -> str:
        name = SAFE_NAME.sub("_", os.path.basename(name or "file")).lstrip(".")
        return name[-100:] or "file"

    async def fetch(self, file_id: str, dest: str,
                    watch: Optional[Callable[[frozenset], Awaitable[None]]] = None
                    ) -> tuple[float, float, str]:
        """Have the local Bot API server download the file, then move it into the job.

        watch, if given, runs as a side task only while get_file is in flight (download progress).
        It gets the temp files that existed before get_file started (they belong to other downloads).
        Returns (download seconds, move seconds, 'rename' or 'copy') for the timing log.
        """
        t0 = time.monotonic()
        watcher = None
        if watch is not None:
            before = await asyncio.to_thread(self.dl_snapshot)
            watcher = asyncio.create_task(watch(before))
        try:
            f = await self.bot.get_file(file_id, request_timeout=1800)
        finally:
            await self.stop(watcher)
        dl = time.monotonic() - t0
        src = os.path.realpath(f.file_path or "")
        if not src.startswith(self.cfg.bot_api_dir + os.sep) or not os.path.isfile(src):
            raise RuntimeError("the Bot API server returned an unexpected file location")
        t1 = time.monotonic()
        how = await asyncio.to_thread(self.move_file, src, dest)
        return dl, time.monotonic() - t1, how

    @staticmethod
    def scan_download(folder: str, now: Optional[float] = None) -> dict[tuple, tuple[int, int]]:
        """Files the Bot API server is downloading: {(name, inode): (received bytes, size)}.

        Regular files only (no symlinks, no folders); with now, only those modified in the last
        30 s. TDLib may write out of order, so a sparse file counts only its allocated blocks
        (st_blocks is missing on Windows). Raises OSError when the folder cannot be read.
        """
        found = {}
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    key = (entry.name, entry.inode())
                except OSError:
                    continue
                if now is not None and now - st.st_mtime > 30:
                    continue
                blocks = getattr(st, "st_blocks", None)
                found[key] = (st.st_size if blocks is None else min(st.st_size, blocks * 512), st.st_size)
        return found

    def dl_snapshot(self) -> frozenset:
        """The temp files that exist right now (no temp dir yet, or unreadable: none)."""
        try:
            return frozenset(self.scan_download(self.dl_dir))
        except OSError:
            return frozenset()

    def pick_download(self, job_id: str, files: dict, total: int,
                      before: frozenset) -> Optional[tuple[tuple, int]]:
        """(key, received bytes) of this job's temp file, or None when it is not known for sure.

        A job follows the one file it claimed. Until then the candidates are files that appeared
        after its get_file started, are not over its size and are not claimed by another job; only
        a single candidate is claimed (an add-on or another user's download could be the other).
        """
        key = self.dl_claims.get(job_id)
        if key in files and files[key][1] <= total:
            return key, files[key][0]
        taken = {k for j, k in self.dl_claims.items() if j != job_id}
        cands = [k for k, (_, size) in files.items() if k not in before and k not in taken and size <= total]
        if len(cands) != 1:
            return None
        self.dl_claims[job_id] = cands[0]
        return cands[0], files[cands[0]][0]

    async def watch_download(self, uid: int, job_id: str, chat, total: int,
                             before: frozenset = frozenset()) -> None:
        """Show the .ipa download percentage on the Receiving panel. Cosmetic: never raises.

        Polls every dl_poll s without any lock. Edits (under the lock) only when the whole
        percentage went up, never during a flood wait, never within min_edit s of any edit of this
        panel (from any path, or a failed attempt of its own) and never within notice_keep s of a
        notice, so the notice stays readable.
        """
        try:
            last_pct, last_at, last_key = -1, time.monotonic(), None
            while True:
                await asyncio.sleep(self.dl_poll)
                try:
                    files = await asyncio.to_thread(self.scan_download, self.dl_dir, time.time())
                except OSError:
                    continue  # no temp dir yet, or it vanished
                picked = self.pick_download(job_id, files, total, before)
                if picked is None:
                    continue
                key, got = picked
                if key != last_key:
                    last_key, last_pct = key, -1  # another file: its percentage may be lower
                pct = got * 100 // total
                now = time.monotonic()
                if (pct <= last_pct or self.held(chat) > 0
                        or now - max(last_at, self.edited.get(job_id, -math.inf)) < self.min_edit
                        or now - self.noticed.get(job_id, -math.inf) < self.notice_keep):
                    continue
                last_at = now  # a failed edit is retried no sooner than a successful one
                async with self.lock(uid):
                    job = self.staging_job(uid)
                    if job is None or job.id != job_id or job.spec.get("ipa"):
                        return
                    self.downloads[job_id] = {"got": got, "total": total}
                    if not self.progress_due(job):
                        continue  # a group: coalesced, the next poll shows the latest percentage
                    view = self.current_view(job)
                    if view.name == "receiving" and await self.show(job, view):
                        last_pct = pct
                        self.progress_sent(job)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("download progress stopped: %s", type(e).__name__)
        finally:
            self.dl_claims.pop(job_id, None)

    @staticmethod
    async def stop(task: Optional[asyncio.Task]) -> None:
        if task is None:
            return
        task.cancel()
        await asyncio.wait([task])  # never raises the task's outcome; our own cancel still propagates

    @staticmethod
    def move_file(src: str, dest: str) -> str:
        """Move src to dest; returns 'rename' or 'copy', whichever really happened.

        The jobs dir and the Bot API data are separate mounts, and Linux refuses rename() across
        mount points (EXDEV) even on one filesystem, so the outcome is only known by trying.
        """
        try:
            os.rename(src, dest)
            return "rename"
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
        shutil.move(src, dest)
        return "copy"

    @staticmethod
    async def quietly(aw: Awaitable) -> Any:
        """Best-effort Telegram call (reactions, deletes, chat actions, menus)."""
        try:
            return await aw
        except Exception as e:
            log.debug("best-effort call failed: %s", type(e).__name__)
            return None

    async def react(self, m: Message, emoji: str) -> None:
        if access.is_group_chat(m.chat.id):
            return  # the panel says it; a group's few calls a minute are kept for panels
        await self.quietly(self.bot.set_message_reaction(
            m.chat.id, m.message_id, [ReactionTypeEmoji(emoji=emoji)]))

    async def reply(self, m: Message, text: str, kb: Optional[InlineKeyboardMarkup] = None) -> Any:
        """Reply to m in its chat and topic; the sent message, or None."""
        return await self.quietly(self.bot.send_message(
            m.chat.id, text, reply_markup=kb, message_thread_id=self.topic(m),
            reply_parameters=ReplyParameters(message_id=m.message_id, allow_sending_without_reply=True)))

    @staticmethod
    def remove_quietly(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    # ---------- panel ----------

    def ctx(self, job: jq.Job) -> ui.Ctx:
        spec, status = job.spec, job.status
        sizes = {}
        names = list(spec.get("files") or []) + list(spec.get("cyan") or [])
        names += [spec.get(k) for k in FIXED]
        for name in names:
            if self.safe_in_name(name):
                try:
                    sizes[name] = os.path.getsize(job.p("in", name))
                except OSError:
                    pass
        pos = total = 0
        if job.state == jq.QUEUED:
            total = sum(1 for j in jq.all_jobs(self.cfg.jobs_dir) if j.state == jq.QUEUED)
            pos = jq.queue_position(self.cfg.jobs_dir, job.id)  # staff jobs run first
        s = self.sessions.get(spec.get("user_id"))
        pending = bool(s and any(jid == job.id for jid, _ in s.pending))
        library, presets, default = [], [], None
        chat = spec.get("chat_id")
        in_group = access.is_group_chat(chat)
        if job.state == jq.STAGING and not in_group:  # Home, the library and presets views only;
            library = self.library_shown(spec.get("user_id"))  # never anything private in a group
            presets, default = self.presets_shown(spec.get("user_id"))
        uid = spec.get("user_id")
        owner = deliver_private = can_read = None
        if in_group:
            owner = (self.store.users.get(uid) or {}).get("name") if isinstance(uid, int) else None
            deliver_private = self.delivers_private(job)
            can_read = (self.store.group(chat) or {}).get("can_read")
        return ui.Ctx(job_id=job.id, spec=spec, status=status, file_sizes=sizes, limits=self.limits(uid, chat),
                      features=self.features_of(uid, chat),
                      queue_pos=pos, queue_total=total, now=time.time(), pending=pending, library=library,
                      presets=presets, default_preset=default,
                      plist_keys=spec.get("plist_keys"), ent_keys=spec.get("ent_keys"),
                      download=self.downloads.get(job.id),
                      upload_started=self.upload_started.get(job.id),
                      in_group=in_group, owner_name=owner if isinstance(owner, str) else "",
                      deliver_private=bool(deliver_private), bot_username=self.me_name,
                      can_read=can_read if isinstance(can_read, bool) else None)

    def delivers_private(self, job: jq.Job) -> bool:
        """A group job's app goes (or went) to its owner's private chat: what happened once it was
        sent (spec["delivered"]), else the group's current setting (unknown group: private)."""
        spec = job.spec
        if spec.get("delivered") in ("private", "group"):
            return spec["delivered"] == "private"
        g = self.store.group(spec.get("chat_id"))
        return g is None or g.get("deliver") != "group"

    def forget_panel(self, job_id: str) -> None:
        self.panels.pop(job_id, None)
        self.edited.pop(job_id, None)
        self.noticed.pop(job_id, None)

    def panel_id(self, job: jq.Job) -> Optional[int]:
        mid = self.panels.get(job.id, job.spec.get("panel"))
        return mid if isinstance(mid, int) and not isinstance(mid, bool) else None

    def store_panel(self, job: jq.Job, mid: int) -> None:
        self.panels[job.id] = mid
        # The worker reads job.json once, when it picks the job, and never writes it; the write is
        # an atomic replace. So a RUNNING job's panel id is kept too and survives a bot restart.
        if job.state in (jq.STAGING, jq.QUEUED, jq.RUNNING):
            job.spec["panel"] = mid
            try:
                job.save_spec()
            except OSError:
                pass

    def hold(self, chat_id, seconds) -> None:
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = 1.0
        self.hold_until[chat_id] = time.time() + min(max(seconds, 0.0), 3600.0)

    def held(self, chat_id) -> float:
        """Seconds left of a flood wait for this chat (0 when there is none)."""
        left = self.hold_until.get(chat_id, 0.0) - time.time()
        if left <= 0:
            self.hold_until.pop(chat_id, None)
            return 0.0
        return left

    # ----- the group flood limiter -----

    @staticmethod
    def limited_chat(method) -> Optional[int]:
        """The group a call writes into (sends, edits, deletes, reactions), or None."""
        cid = getattr(method, "chat_id", None)
        if access.is_group_chat(cid) and type(method).__name__.startswith(LIMITED_METHODS):
            return cid
        return None

    async def limit(self, method, call: Callable[[], Awaitable[Any]]) -> Any:
        """GroupBot's choke point: a call into a group starts no sooner than group_gap s after the
        previous one there (all jobs, all users). The slot is reserved before waiting, so calls
        keep their order and a long upload never blocks the next slot. A flood wait holds the chat:
        it is checked on entry and again every time a waiting call wakes up (a RetryAfter may have
        come in while it slept), so no call that was already waiting goes out during the wait."""
        chat = self.limited_chat(method)
        if chat is None:
            return await call()
        doc = isinstance(method, SendDocument)
        self.check_held(chat, method, doc)
        now = self.gclock()
        at = max(now, self.next_slot.get(chat, -math.inf))
        if len(self.next_slot) > 1000:
            self.next_slot = {k: v for k, v in self.next_slot.items() if v > now}
            self.last_start = {k: v for k, v in self.last_start.items() if v + self.group_gap > now}
            self.ghold = {k: v for k, v in self.ghold.items() if v > now}
        self.next_slot[chat] = at + self.group_gap
        while True:
            # the reserved slot, never sooner than group_gap after the call that really went out
            # last (a call that woke up late pushes the next one back), and never inside a flood
            # wait (only the document waits it out; anything else fails at once)
            self.check_held(chat, method, doc, now)
            ready = max(at, self.last_start.get(chat, -math.inf) + self.group_gap,
                        self.ghold.get(chat, -math.inf))
            if now >= ready:
                break
            await self.answer_early()  # a button press waiting for the slot: stop its spinner now
            await self.gsleep(ready - now)
            now = self.gclock()
        self.last_start[chat] = now
        self.next_slot[chat] = max(self.next_slot[chat], now + self.group_gap)
        if self.group_calls is not None:
            self.group_calls.append((now, method))
        try:
            return await call()
        except TelegramRetryAfter as e:
            self.hold(chat, e.retry_after)
            try:
                wait = min(max(float(e.retry_after), 0.0), 3600.0)
            except (TypeError, ValueError):
                wait = 1.0
            end = self.gclock() + wait
            self.ghold[chat] = max(self.ghold.get(chat, -math.inf), end)
            self.next_slot[chat] = max(self.next_slot.get(chat, -math.inf), end)
            raise

    def check_held(self, chat: int, method, doc: bool, now: Optional[float] = None) -> None:
        """Raise GroupHeld while this group is in a flood wait, except for a document (the patched
        app), which waits for the end of it instead. Callers hold a user lock: the next render
        retries."""
        if doc:
            return
        left = self.held(chat)
        if left <= 0:
            now = self.gclock() if now is None else now
            left = self.ghold.get(chat, -math.inf) - now
        if left > 0:
            raise GroupHeld(method=method, message="Too Many Requests: held", retry_after=max(1, math.ceil(left)))

    async def answer_early(self, text: Optional[str] = None, alert: bool = False) -> None:
        """Answer the button press being handled in a group now (CB_ANSWER, set by on_button), once:
        before a panel edit waits for the group's slot, so Telegram gets the answer in time."""
        holder = CB_ANSWER.get()
        if holder is None or holder["done"]:
            return
        holder["done"] = True
        q = holder["q"]
        if text:
            await self.quietly(q.answer(text, show_alert=alert))
        else:
            await self.quietly(q.answer())

    def slot_free(self, chat_id) -> bool:
        """A call into this chat would go out now (always true outside groups)."""
        if not access.is_group_chat(chat_id):
            return True
        return self.held(chat_id) <= 0 and self.gclock() >= self.next_slot.get(chat_id, -math.inf)

    def progress_due(self, job: jq.Job) -> bool:
        """A droppable progress edit (tracker, download %, upload clock) may go out now: always in
        private; in a group only when its slot is free and group_progress s passed for this job.
        Dropping is coalescing: the next poll renders the latest state."""
        chat = job.spec.get("chat_id")
        if not access.is_group_chat(chat):
            return True
        return self.slot_free(chat) and self.gclock() - self.gprogress.get(job.id, -math.inf) >= self.group_progress

    def progress_sent(self, job: jq.Job) -> None:
        if access.is_group_chat(job.spec.get("chat_id")):
            if len(self.gprogress) > 10000:
                self.gprogress.clear()
            self.gprogress[job.id] = self.gclock()

    async def edit_panel(self, chat_id, mid: int, text: str,
                         kb: Optional[InlineKeyboardMarkup]) -> str:
        """'ok', 'gone' (send a new panel) or 'error' (leave it; the next render retries)."""
        try:
            await self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=mid, reply_markup=kb)
            return "ok"
        except TelegramRetryAfter as e:
            if not isinstance(e, GroupHeld):
                self.hold(chat_id, e.retry_after)
            return "error"  # never sleep while holding a user lock
        except TelegramBadRequest as e:
            low = (e.message or "").lower()
            if "not modified" in low:
                return "ok"
            if any(g in low for g in GONE):
                return "gone"
            log.warning("panel edit failed: %s", e.message)
            return "error"
        except Exception as e:
            log.warning("panel edit failed: %s", type(e).__name__)
            return "error"

    @staticmethod
    def thread_of(job: jq.Job) -> Optional[int]:
        """The forum topic a group job lives in (spec["thread_id"]), or None."""
        t = job.spec.get("thread_id")
        return t if isinstance(t, int) and not isinstance(t, bool) and t > 0 else None

    @staticmethod
    def topic(m: Message) -> Optional[int]:
        """The forum topic m was written in (None outside forum topics: a plain reply thread's id
        must not be sent back)."""
        t = m.message_thread_id
        return t if m.is_topic_message and isinstance(t, int) and t > 0 else None

    def group_reply(self, job: jq.Job) -> Optional[ReplyParameters]:
        """A new group panel answers the user's .ipa message (spec["reply_to"])."""
        r = job.spec.get("reply_to")
        if access.is_group_chat(job.spec.get("chat_id")) and isinstance(r, int) and not isinstance(r, bool) and r > 0:
            return ReplyParameters(message_id=r, allow_sending_without_reply=True)
        return None

    async def put(self, job: jq.Job, text: str, kb: Optional[InlineKeyboardMarkup],
                  bump: bool = False, force: bool = False) -> bool:
        """Show text on the job's panel: edit it in place, or (bump/gone) post a new one.

        In a group a bump edits in place (a delete and a send cost two of the group's few calls a
        minute) unless force (/start, /status there). Returns False when nothing was shown (the
        caller may retry later).
        """
        chat = job.spec.get("chat_id")
        group = access.is_group_chat(chat)
        if group and bump and not force:
            bump = False
        mid = self.panel_id(job)
        if mid is not None and not bump:
            result = await self.edit_panel(chat, mid, text, kb)
            if result == "ok":
                self.edited[job.id] = time.monotonic()
            if result != "gone":
                return result == "ok"
        elif mid is not None:
            await self.quietly(self.bot.delete_message(chat, mid))
        try:
            if group:
                m = await self.bot.send_message(chat, text, reply_markup=kb, message_thread_id=self.thread_of(job),
                                                reply_parameters=self.group_reply(job))
            else:
                m = await self.bot.send_message(chat, text, reply_markup=kb)
        except TelegramRetryAfter as e:
            if not isinstance(e, GroupHeld):
                self.hold(chat, e.retry_after)
            return False
        except Exception as e:
            log.warning("panel send failed: %s", type(e).__name__)
            return False
        self.store_panel(job, m.message_id)
        self.edited[job.id] = time.monotonic()
        return True

    async def show(self, job: jq.Job, view: ui.View, bump: bool = False, force: bool = False) -> bool:
        """Render a view onto the job's panel. Returns False when nothing was shown."""
        if job.state == jq.STAGING and view.name in STAGING_PAGES:
            self.session(job.spec.get("user_id")).view = view.name
        if view.name == "kill":
            self.confirming.add(job.id)   # the tracker leaves the confirm view alone
        else:
            self.confirming.discard(job.id)
        try:
            text, kb = ui.render(view, self.ctx(job))
        except Exception:
            log.exception("render failed for view %s", view.name)
            return False
        shown = await self.put(job, text, kb, bump=bump, force=force)
        if shown and (view.notice is not None or view.error is not None):
            self.noticed[job.id] = time.monotonic()
        elif shown:
            self.noticed.pop(job.id, None)
        return shown

    def progress_view(self, job: jq.Job, notice=None) -> ui.View:
        if job.cancel_requested():
            return ui.View("cancelling", notice=notice)
        return ui.View("queued" if job.state == jq.QUEUED else "running", notice=notice)

    def current_view(self, job: jq.Job, notice=None) -> ui.View:
        if job.state != jq.STAGING:
            return self.progress_view(job, notice)
        if not job.spec.get("ipa"):
            return ui.View("receiving", notice=notice)  # the .ipa is still downloading
        s = self.session(job.spec.get("user_id"))
        if s.awaiting == (job.id, RENAME) and s.renaming:
            return ui.View("rename", prompt_key=s.renaming, notice=notice)
        if s.awaiting == (job.id, PRESET_RENAME) and s.renaming:
            return ui.View("preset_rename", prompt_key=s.renaming, notice=notice)
        if s.awaiting == (job.id, PRESET_NAME):
            return ui.View("preset_name", notice=notice)
        if s.awaiting and s.awaiting[0] == job.id:
            return ui.View("prompt", prompt_key=s.awaiting[1], notice=notice)
        name = s.view if s.view in STAGING_PAGES and s.view not in PROMPT_VIEWS else "home"
        return ui.View(name, notice=notice)

    async def notify(self, m: Message, note: ui.Html, fallback: Optional[str] = None) -> None:
        """Show a notice on the user's panel in this chat, or reply to m when there is none."""
        uid = m.from_user.id
        async with self.lock(uid):
            job = self.user_job(uid)
            if job is not None and self.chat_of(job) == m.chat.id:
                await self.show(job, self.current_view(job, note))
                return
        await self.reply(m, fallback if fallback is not None else note)

    # ---------- handlers ----------

    def _register(self) -> None:
        dp = self.dp
        dp.update.outer_middleware(self.gate)
        private = F.chat.type == "private"
        # The control panel first: an open panel prompt takes the staff member's next message
        # (a forwarded .ipa must not start a job), then /admin and its buttons.
        dp.message.register(self.admin.on_prompt, private, self.admin.has_prompt)
        dp.message.register(self.admin.cmd_admin, private, Command("admin", ignore_case=True))
        dp.callback_query.register(self.admin.on_button, F.data.startswith(admin.PREFIX))
        dp.callback_query.register(self.admin.on_access_button, self.admin.is_access_cb)
        # A command message naming two or more commands goes to the command path whatever its first
        # token is: '/cancel /igg' must not cancel, '/library /igg' must not only list.
        dp.message.register(self.on_text, private, F.text, self.is_multi_command)
        dp.message.register(self.cmd_start, private, CommandStart(ignore_case=True))
        dp.message.register(self.cmd_start, private, Command("help", ignore_case=True))
        dp.message.register(self.cmd_status, private, Command("status", ignore_case=True))
        dp.message.register(self.cmd_cancel, private, Command("cancel", ignore_case=True))
        dp.message.register(self.cmd_library, private, Command("library", ignore_case=True))
        dp.message.register(self.on_document, private, F.document)
        dp.message.register(self.on_photo, private, F.photo)
        dp.message.register(self.on_text, private, F.text)
        # Groups (only reached when the gate let the update through: groups on, group allowed).
        # Command() checks an @mention: a command for another bot is not ours.
        group = F.chat.type.in_(GROUP_TYPES)
        dp.message.register(self.group_text, group, F.text, self.is_multi_command)  # '/cancel /x' never cancels
        dp.message.register(self.group_start, group, CommandStart(ignore_case=True))
        dp.message.register(self.group_start, group, Command("help", ignore_case=True))
        dp.message.register(self.cmd_status, group, Command("status", ignore_case=True))
        dp.message.register(self.cmd_cancel, group, Command("cancel", ignore_case=True))
        dp.message.register(self.group_go, group, Command("go", ignore_case=True))
        dp.message.register(self.group_private_only, group, Command("library", ignore_case=True))
        dp.message.register(self.on_document, group, F.document)
        dp.message.register(self.on_photo, group, F.photo)
        dp.message.register(self.group_text, group, F.text)
        dp.callback_query.register(self.on_button)

    async def gate(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                   event: TelegramObject, data: dict) -> Any:
        """Who may use the bot, decided before any handler (so before any download).

        Private chats: owners always pass; banned users are dropped silently; /admin and the
        panel's buttons pass for staff only. Everyone else gets access.Store.access(): ok passes,
        the rest are refused here (see refuse). Groups and supergroups: group_gate. Anything else
        (channels) is ignored.
        """
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if isinstance(event, Update) and event.my_chat_member is not None:
            await self.on_my_chat_member(event.my_chat_member)
            return None
        if user is None:
            return None
        if chat is not None and chat.type in GROUP_TYPES:
            return await self.group_gate(handler, event, data, user, chat)
        if chat is None or chat.type != "private":
            log.info("ignored update from a non-private chat")
            return None
        uid = user.id
        try:
            self.store.seen(uid, user.first_name, user.username)
        except Exception as e:  # the registry must never stop an update
            log.error("user registry update failed: %s", type(e).__name__)
        m = event.message if isinstance(event, Update) else None
        q = event.callback_query if isinstance(event, Update) else None
        if self.store.is_owner(uid):
            return await handler(event, data)
        if self.store.is_banned(uid):
            self.log_refusal(uid, access.BANNED)
            await self.admin.revoke(uid, q)
            return None  # silently
        if self.admin.is_admin_update(m, q):
            if self.store.is_staff(uid):
                return await handler(event, data)
            self.log_refusal(uid, "admin")
            # Someone who had a panel and lost their role gets an alert and their panel buttons go;
            # anyone else (a crafted button) gets nothing at all.
            await self.admin.revoke(uid, q)
            return None
        member = None
        if self.store.needs_membership(uid):
            member = await self.admin.is_member(uid)
        decision = self.store.access(uid, member)
        if decision == access.OK:
            if uid not in self.admitted:
                if len(self.admitted) > 20000:
                    self.admitted.clear()
                self.admitted.add(uid)
            return await handler(event, data)
        if q is not None and self.admin.is_access_cb(q) and decision in FLOW_DECISIONS:
            return await self.admin.on_access_button(q, decision)  # I agree / Ask for access / I joined
        await self.refuse(uid, decision, m, q)
        return None

    def was_admitted(self, uid: int) -> bool:
        """Did uid use the bot before (so a button they press is one of ours)? Let through since
        start, a job counted or the rights notice accepted, a Patch again recipe, or a role
        they once had (the audit log). A stranger matches none of these."""
        if uid in self.admitted or self.admin.was_staff(uid):
            return True
        e = self.store.users.get(uid) or {}
        if e.get("total") or e.get("terms"):
            return True
        return os.path.exists(self.recipe_path(uid)) or self.admin.had_role(uid)

    def log_refusal(self, uid: int, why: str) -> None:
        now = time.monotonic()
        if now - self.denied_log.get(uid, -math.inf) >= DENY_LOG_EVERY:
            if len(self.denied_log) > 10000:
                self.denied_log.clear()
            self.denied_log[uid] = now
            log.info("refused updates from user id %s (%s)", uid, why)

    async def refuse(self, uid: int, decision: str, m: Optional[Message], q: Optional[CallbackQuery]) -> None:
        """A refused update. Silent unless the settings say 'message', except the flows a user can
        act on (terms, request, membership), which always answer /start. A message gets the 'why'
        at most once per DENY_REPLY_EVERY (/start always); a button gets an alert. While silent,
        a button from someone who used the bot before (their old job panel) gets an empty answer
        so its spinner stops; a stranger's gets nothing at all."""
        self.log_refusal(uid, decision)
        say = self.store.settings["access"]["deny_reply"] == "message"
        flow = decision in FLOW_DECISIONS
        if decision == access.MAINTENANCE:
            # only people who could use the bot otherwise learn that it is in maintenance
            flow = (self.store.role_of(uid) == access.USER
                    or self.store.settings["access"]["guests"] != "none")
        if q is not None:
            if say or flow:
                await self.quietly(q.answer(self.admin.deny_alert(uid, decision), show_alert=True))
            elif self.was_admitted(uid):
                await self.quietly(q.answer())
            return
        if m is None:
            return
        text = (m.text or "").strip().lower()
        is_start = text.split("@")[0].split(" ")[0] in ("/start", "/help")
        if not (say or flow):
            return
        now = time.monotonic()
        if not (is_start and flow) and now - self.denied_reply.get(uid, -math.inf) < DENY_REPLY_EVERY:
            return
        if len(self.denied_reply) > 10000:
            self.denied_reply.clear()
        self.denied_reply[uid] = now
        body, kb = self.admin.deny_message(uid, decision)
        await self.quietly(self.bot.send_message(m.chat.id, body, reply_markup=kb))

    # ----- groups: the gate -----

    async def group_gate(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                         event: TelegramObject, data: dict, user, chat) -> Any:
        """An update from a group or supergroup. With groups off (the default) it is ignored as
        before: no handler, no call, nothing stored. Otherwise only a real user (not an anonymous
        admin, a channel, an automatic forward or a bot) writing in an allowed, unpaused group
        whom Store.group_access admits reaches a handler. Refusals are silent except the user's
        own /start (one short reason), the rights notice, and alerts for buttons."""
        if not self.store.groups_enabled():
            log.info("ignored update from a non-private chat")
            return None
        m = event.message if isinstance(event, Update) else None
        q = event.callback_query if isinstance(event, Update) else None
        if m is None and q is None:
            return None
        cid = chat.id
        if m is not None and (m.migrate_to_chat_id or m.migrate_from_chat_id):
            await self.migrate(m)
            return None
        g = self.store.group(cid)
        if m is not None and (m.sender_chat is not None or m.is_automatic_forward):
            # A channel post, an automatic forward, or an admin writing as the group itself.
            if (m.sender_chat is not None and m.sender_chat.id == cid and g is not None and not g["paused"]
                    and await self.addressed(m)):
                await self.anon_notice(m)
            return None
        if user.is_bot:
            return None
        uid = user.id
        if m is not None and not await self.relevant(m):
            return None  # chatter (the bot sees it all when it is an admin): not for us
        if self.admin.is_admin_update(m, q):
            return None  # the control panel lives in private chats only
        if g is None:
            # Not allowed: silent, except that staff who may allow it get the Allow message.
            if m is not None and self.store.perm(uid, "settings") and await self.is_group_start(m):
                await self.offer_group(uid, chat)
            return None
        decision = self.store.group_access(uid, cid)
        if decision == access.BANNED:
            await self.group_refuse(uid, decision, user, m, q)  # nothing at all (an empty answer)
            return None
        if q is not None and self.admin.is_access_cb(q):
            await self.group_access_button(q, uid, decision)
            return None
        if decision == access.OK:
            await self.group_seen(uid, user, m, q)
            if uid not in self.admitted:
                if len(self.admitted) > 20000:
                    self.admitted.clear()
                self.admitted.add(uid)
            return await handler(event, data)
        await self.group_refuse(uid, decision, user, m, q)
        return None

    async def group_seen(self, uid: int, user, m: Optional[Message], q: Optional[CallbackQuery]) -> None:
        """Keep an admitted group user's registry entry fresh (their name on their panel). Only
        someone already known, a button press, or a message meant for the bot (an .ipa, one of its
        group commands, a reply to it) is registered: group chatter that the bot sees as an admin
        must not fill the registry. Group activity never clears 'blocked': only a private update
        shows that the user can be messaged again."""
        if not (uid in self.store.users or q is not None or (m is not None and await self.for_bot(m))):
            return
        try:
            self.store.seen(uid, user.first_name, user.username, keep_blocked=True)
        except Exception as e:
            log.error("user registry update failed: %s", type(e).__name__)

    async def for_bot(self, m: Message) -> bool:
        """An .ipa, one of the bot's group commands, or a reply to the bot."""
        if m.document is not None and (m.document.file_name or "").lower().endswith(".ipa"):
            return True
        return self.replies_to_bot(m) or await self.command_name(m) in GROUP_COMMANDS

    def replies_to_bot(self, m: Message) -> bool:
        r = m.reply_to_message
        return r is not None and r.from_user is not None and r.from_user.id == self.bot.id

    async def relevant(self, m: Message) -> bool:
        """A group message that may concern the bot: a file, a photo, a command, or a reply to one
        of the bot's messages. Anything else is chatter and never reaches a handler."""
        if m.document is not None or m.photo:
            return True
        text = m.text or ""
        if text.lstrip().startswith("/"):
            return True
        return text != "" and self.replies_to_bot(m)

    async def addressed(self, m: Message) -> bool:
        """A message clearly meant for the bot: an .ipa, or a command (bare or @this bot)."""
        if m.document is not None and (m.document.file_name or "").lower().endswith(".ipa"):
            return True
        return await self.command_name(m) is not None

    async def command_name(self, m: Message) -> Optional[str]:
        """The command m starts with ('/name' or '/name@thisbot', lower case), or None (no command,
        or one for another bot)."""
        text = (m.text or "").strip()
        if not text.startswith("/"):
            return None
        head = text.split(maxsplit=1)[0][1:]
        name, _, mention = head.partition("@")
        if mention:
            names = {n.lower() for n in await self.bot_usernames()}
            if mention.lower() not in names:
                return None
        return name.lower() or None

    async def is_group_start(self, m: Message) -> bool:
        return await self.command_name(m) in GROUP_STARTS

    async def anon_notice(self, m: Message) -> None:
        """'Turn off Remain anonymous to use me here', at most once per ANON_NOTICE_EVERY per group."""
        now = time.monotonic()
        cid = m.chat.id
        if now - self.anon_noticed.get(cid, -math.inf) < ANON_NOTICE_EVERY:
            return
        if len(self.anon_noticed) > 1000:
            self.anon_noticed.clear()
        self.anon_noticed[cid] = now
        log.info("anonymous admin in group %s told to write as themselves", cid)
        await self.reply(m, ui.ANON_ADMIN_HTML)

    async def offer_group(self, uid: int, chat) -> None:
        """Staff (perm settings) sent /start in a group that isn't allowed: note it as pending and
        send them the Allow / Ignore message in private (at most once a minute per group)."""
        now = time.monotonic()
        key = ("offer", chat.id)
        if now - self.anon_noticed.get(key, -math.inf) < 60:
            return
        self.anon_noticed[key] = now
        async with self.store.lock:
            self.store.add_pending_group(uid, chat.id, chat.title or "")
        await self.admin.send_group_added(uid, chat.id, chat.title or "")

    def group_alert(self, decision: str) -> str:
        return admin_ui.group_denial_alert(decision, self.store.settings)

    async def group_refuse(self, uid: int, decision: str, user, m: Optional[Message],
                           q: Optional[CallbackQuery]) -> None:
        """A refused group update. A button gets an alert; a message gets nothing, except the
        user's own /start (one short reason, at most once per DENY_REPLY_EVERY unless it is the
        rights notice) and an .ipa while the rights notice is pending (once per DENY_REPLY_EVERY).
        Banned people get nothing at all."""
        self.log_refusal(uid, decision)
        if decision == access.BANNED:
            if q is not None:
                await self.quietly(q.answer())
            return
        if q is not None:
            await self.quietly(q.answer(self.group_alert(decision), show_alert=True))
            return
        if m is None:
            return
        is_start = await self.is_group_start(m)
        is_ipa = m.document is not None and (m.document.file_name or "").lower().endswith(".ipa")
        if not (is_start or (decision == access.TERMS and is_ipa)):
            return
        now = time.monotonic()
        key = (m.chat.id, uid)
        if not (is_start and decision == access.TERMS) and now - self.denied_reply.get(key, -math.inf) < DENY_REPLY_EVERY:
            return
        if len(self.denied_reply) > 10000:
            self.denied_reply.clear()
        self.denied_reply[key] = now
        text, kb = admin_ui.group_denial(decision, self.store.settings, uid=uid, name=user.first_name,
                                         bot_username=self.me_name)
        sent = await self.reply(m, text, kb)
        if decision == access.TERMS and isinstance(sent, Message):
            # the rights notice: someone else pressing its button is told whose it is
            if len(self.terms_msgs) >= TERMS_MSGS_MAX:
                self.terms_msgs.pop(next(iter(self.terms_msgs)))
            self.terms_msgs[(m.chat.id, sent.message_id)] = (uid, user.first_name)

    async def group_access_button(self, q: CallbackQuery, uid: int, decision: str) -> None:
        """✅ I agree on a group rights notice ('acc:ok:<uid>': only that user may accept it); any
        other gate button pressed in a group just gets an alert. The presser's own decision comes
        first (the gate already gave banned people an empty answer). A button naming someone else
        never looks that id up: only a rights notice the bot sent to them here shows their name
        (kept from when it was sent), anything else gets a fixed alert."""
        verb = admin_ui.parse_gate(q.data)
        target = admin_ui.gate_uid(q.data)
        msg = q.message
        if decision not in (access.OK, access.TERMS):
            await self.quietly(q.answer(self.group_alert(decision), show_alert=True))
            return
        if verb != "ok" or target != uid:
            if decision == access.TERMS:
                alert = admin_ui.denial_alert(access.TERMS)
            elif not target or target == uid:
                alert = admin_ui.TERMS_OK_ALERT
            else:
                sent_to = (self.terms_msgs.get((msg.chat.id, msg.message_id))
                           if isinstance(msg, Message) else None)
                alert = (ui.owner_only_alert(sent_to[1]) if sent_to is not None and sent_to[0] == target
                         else NOT_YOURS_ALERT)
            await self.quietly(q.answer(alert, show_alert=True))
            return
        if decision == access.TERMS:
            async with self.store.lock:
                self.store.accept_terms(uid)
            log.info("rights notice accepted in a group by user id %s", uid)
        # answered before the edit: the edit may wait behind this group's flood limiter, and this
        # path runs from group_gate, outside on_button (no CB_ANSWER), so nothing answers it early
        await self.quietly(q.answer(admin_ui.TERMS_OK_ALERT, show_alert=True))
        if isinstance(msg, Message):
            self.terms_msgs.pop((msg.chat.id, msg.message_id), None)
            await self.quietly(self.bot.edit_message_reply_markup(chat_id=msg.chat.id, message_id=msg.message_id,
                                                                  reply_markup=None))

    async def on_my_chat_member(self, u: ChatMemberUpdated) -> None:
        """The bot was added to, removed from, promoted or demoted in a group. Added by staff who
        may allow groups: noted as pending and they get Allow / Ignore in private. Added by anyone
        else to a group that isn't allowed: the bot leaves when leave_unknown is on. Removed: an
        allowed group is marked gone. Promoted/demoted: can_read is updated.

        Upgrading a basic group to a supergroup gives it a new id, and this update for the new id
        may be handled before the migrate service message: the bot showing up in an unknown
        supergroup waits migrate_wait s and looks again before leaving or noting it."""
        chat = u.chat
        if chat.type not in GROUP_TYPES:
            return  # a private chat blocked or unblocked the bot: nothing to do
        if not self.store.groups_enabled():
            log.info("ignored update from a non-private chat")
            return
        cid = chat.id
        new, old = admin.member_status(u.new_chat_member), admin.member_status(u.old_chat_member)
        inside = ("member", "administrator", "creator", "restricted")
        actor = u.from_user.id if u.from_user is not None and not u.from_user.is_bot else 0
        async with self.store.lock:  # ordered with migrate() moving an entry to its new id
            g = self.store.group(cid)
        if new not in inside:
            self.joined_read.pop(cid, None)
            if g is not None:
                async with self.store.lock:
                    self.store.set_group_gone(cid, True)
            log.info("bot left or was removed from group %s", cid)
            return
        joined = old not in inside
        if g is None and joined and chat.type == "supergroup" and self.migrate_wait > 0:
            await asyncio.sleep(self.migrate_wait)  # maybe an allowed group being upgraded
            async with self.store.lock:
                g = self.store.group(cid)
        if g is not None:
            can_read = await self.read_state(new, joined)
            async with self.store.lock:
                if self.store.group(cid) is None:
                    return  # removed meanwhile
                if self.store.group(cid).get("gone"):
                    self.store.set_group_gone(cid, False)
                self.store.set_group_can_read(cid, can_read)
            return
        if not joined:
            return  # promoted or demoted in a group that isn't allowed
        if actor and self.store.perm(actor, "settings"):
            if len(self.joined_read) > 100:
                self.joined_read.pop(next(iter(self.joined_read)))
            self.joined_read[cid] = await self.privacy_off()  # for can_read once it is allowed
            async with self.store.lock:
                self.store.add_pending_group(actor, cid, chat.title or "")
            log.info("added to group %s by staff user id %s: waiting to be allowed", cid, actor)
            await self.admin.send_group_added(actor, cid, chat.title or "")
            return
        if self.store.settings["groups"]["leave_unknown"]:
            log.info("left group %s: added by someone who can't allow groups", cid)
            await self.quietly(self.bot.leave_chat(cid))

    async def privacy_off(self) -> Optional[bool]:
        """BotFather privacy mode is off now (a fresh getMe; None when it failed). It only applies
        to groups the bot joins from now on: a group keeps the mode it had when the bot was added."""
        me = await self.quietly(self.bot.get_me())
        if me is None:
            return None
        return bool(getattr(me, "can_read_all_group_messages", False))

    async def read_state(self, status: str, joined: bool) -> Optional[bool]:
        """can_read for the bot's status in a group: an admin sees everything; a member that has
        just joined sees everything when privacy mode is off now; otherwise unknown (None: the
        panel and /start show the hint), because getMe tells today's setting, not the one the
        group got when the bot was added."""
        if status in ("administrator", "creator"):
            return True
        if joined:
            return await self.privacy_off()
        return None

    async def check_group_read(self, cid: int) -> None:
        """Best effort: record whether the bot sees every message in an allowed group (on Allow).
        A plain member: what privacy mode was when it joined (noted then), else unknown."""
        cm = await self.quietly(self.bot.get_chat_member(cid, self.bot.id))
        if cm is None:
            return
        status = admin.member_status(cm)
        can_read = True if status in ("administrator", "creator") else self.joined_read.get(cid)
        async with self.store.lock:
            self.store.set_group_can_read(cid, can_read)

    async def migrate(self, m: Message) -> None:
        """A group became a supergroup (a new chat id): move its entry and its jobs to the new id.
        Both service messages (in the old and in the new chat) arrive; the second changes nothing.
        Panels are posted again in the new chat (message ids do not carry over)."""
        if m.migrate_to_chat_id:
            old, new = m.chat.id, m.migrate_to_chat_id
        else:
            old, new = m.migrate_from_chat_id, m.chat.id
        if not (access.valid_group_id(old) and access.valid_group_id(new)) or old == new:
            return
        async with self.store.lock:
            moved = self.store.migrate_group(old, new)
        n = 0
        for job in jq.all_jobs(self.cfg.jobs_dir):
            if job.spec.get("chat_id") != old:
                continue
            uid = job.spec.get("user_id")
            async with self.lock(uid):
                cur = jq.load(self.cfg.jobs_dir, job.id)
                if cur is None or cur.spec.get("chat_id") != old:
                    continue
                cur.spec["chat_id"] = new
                for k in ("panel", "reply_to", "thread_id"):
                    cur.spec.pop(k, None)
                self.panels.pop(cur.id, None)
                try:
                    cur.save_spec()
                    n += 1
                except OSError as e:
                    log.warning("could not move a job to the new group id: %s", type(e).__name__)
        for d in (self.hold_until, self.next_slot, self.last_start, self.ghold):
            if old in d:
                d[new] = d.pop(old)
        if moved or n:
            log.info("group %s became %s: entry moved=%s, %d job(s) moved", old, new, moved, n)

    async def bump_user_panel(self, uid: int, chat=None, force: bool = False) -> bool:
        """Re-post the user's panel at the bottom of this chat (default: their private chat); a
        panel in another chat is left alone."""
        async with self.lock(uid):
            job = self.user_job(uid)
            if job is None or self.chat_of(job) != (uid if chat is None else chat):
                return False
            await self.show(job, self.current_view(job), bump=True, force=force)
            return True

    def welcome(self, uid: int) -> str:
        """The /start text: the env limits for staff, the user's own limits otherwise, plus the
        panel's welcome line and the maintenance text while it is on."""
        st = self.store.settings
        extra = st["texts"]["welcome_extra"] or None
        maint = (st["maintenance"]["text"] or "") if st["maintenance"]["on"] else None
        if self.store.is_owner(uid):
            if extra is None and maint is None:
                return ui.welcome(self.limits())  # the owner's text, unchanged
            return ui.welcome(self.limits(), extra=extra, maintenance=maint)
        if self.store.is_staff(uid):
            return ui.welcome(self.limits(), extra=extra, maintenance=maint,
                              features=self.features_of(uid))
        return ui.welcome(self.limits(uid), tier=self.lim(uid), jobs_today=self.store.jobs_today(uid),
                          extra=extra, maintenance=maint, features=self.features_of(uid))

    async def cmd_start(self, m: Message) -> None:
        await self.quietly(m.answer(self.welcome(m.from_user.id)))
        await self.bump_user_panel(m.from_user.id)

    async def cmd_status(self, m: Message) -> None:
        uid, chat = m.from_user.id, m.chat.id
        if await self.bump_user_panel(uid, chat, force=True):
            return
        if self.user_job(uid) is not None:  # their panel is in another chat
            await self.reply(m, ui.notice("setup_elsewhere"))
            return
        n = len(jq.active_jobs(self.cfg.jobs_dir))
        text = ui.status_idle(n, self.lim(uid, chat).queue, self.free_gb())
        if access.is_group_chat(chat):
            await self.reply(m, text)
        else:
            await self.quietly(m.answer(text))

    async def cmd_cancel(self, m: Message) -> None:
        """Stop the user's job. In a group only a job of that group; in private any of theirs."""
        uid, chat = m.from_user.id, m.chat.id
        group = access.is_group_chat(chat)
        elsewhere = False
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is not None and (not group or self.chat_of(job) == chat):
                s.awaiting = None
                await self.discard(job, s)
                return
            elsewhere = job is not None
            job = self.user_active_job(uid)
            if job is not None and (not group or self.chat_of(job) == chat):
                if not elsewhere:
                    s.awaiting = None
                job.request_cancel()
                await self.show(job, ui.View("cancelling"))
                return
            elsewhere = elsewhere or job is not None
        if group:
            await self.reply(m, ui.notice("setup_elsewhere") if elsewhere else ui.NOTHING_TO_CANCEL)
        else:
            await self.quietly(m.answer(ui.NOTHING_TO_CANCEL))

    # ----- group commands and text -----

    async def group_start(self, m: Message) -> None:
        """/start or /help in an allowed group: the short group welcome (plus, for staff who can
        change it, a hint when the bot can't see every message), then the user's panel if it is here."""
        uid, chat = m.from_user.id, m.chat.id
        await self.bot_usernames()
        g = self.store.group(chat) or {}
        st = self.store.settings
        maint = (st["maintenance"]["text"] or "") if st["maintenance"]["on"] else None
        staff = self.store.is_staff(uid)
        text = ui.group_welcome(self.limits(uid, chat), tier=None if staff else self.lim(uid, chat),
                                jobs_today=None if staff else self.store.jobs_today(uid),
                                features=self.features_of(uid, chat), deliver_private=g.get("deliver") != "group",
                                bot_username=self.me_name, maintenance=maint,
                                can_read=g.get("can_read") if isinstance(g.get("can_read"), bool) else None)
        if self.store.perm(uid, "settings") and g.get("can_read") is not True:
            text = f"{text}\n\n{ui.cant_read_html(self.me_name)}"
        await self.reply(m, text)
        await self.bump_user_panel(uid, chat, force=True)

    async def group_go(self, m: Message) -> None:
        """/go in a group: start the user's setup made in this group."""
        uid, chat = m.from_user.id, m.chat.id
        alert = None
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is not None and self.chat_of(job) == chat:
                alert, _ = await self.start_job(s, job)
                if alert != ui.ALREADY_BUSY:
                    return  # queued, or the panel says why not
            other = self.user_job(uid)
        if alert is None:
            alert = ui.notice("setup_elsewhere") if other is not None else ui.SEND_IPA_FIRST
        await self.reply(m, alert)

    async def group_private_only(self, m: Message) -> None:
        """/library (and any other private-only path) in a group: 'Open me in private for that'."""
        await self.bot_usernames()
        await self.reply(m, ui.notice("private_only", bot=self.me_name))

    async def group_text(self, m: Message) -> None:
        """Text in a group counts only as the answer to the user's own open value prompt: a reply
        to their panel (the prompt message) by them. A command message (reply commands) is
        private-only: refused when it is plainly meant as one (a reply to an .ipa, or the user
        has a setup here). Anything else is ignored."""
        uid, chat = m.from_user.id, m.chat.id
        text = m.text or ""
        r = m.reply_to_message
        reaction = None
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            here = job is not None and self.chat_of(job) == chat
            aw = s.awaiting
            if (here and r is not None and r.from_user is not None and r.from_user.id == self.bot.id
                    and r.message_id == self.panel_id(job) and aw and aw[0] == job.id
                    and aw[1] in opt.VALUE_CODES):
                reaction = await self.answer_value(s, job, aw, text)
        if reaction is not None:
            return
        if not text.lstrip().startswith("/"):
            return
        names = cmds.tokenize(text, await self.bot_usernames())
        replied_ipa = (r is not None and r.document is not None
                       and (r.document.file_name or "").lower().endswith(".ipa"))
        if names is not None and (here or replied_ipa):
            await self.notify(m, ui.notice("private_only", bot=self.me_name))

    async def discard(self, job: jq.Job, s: Session) -> None:
        """Delete a staging job; its panel becomes the 'Cancelled' receipt. Caller holds the lock."""
        text, _ = ui.render(ui.View("cancelled"), self.ctx(job))
        await self.put(job, text, None)
        job.delete()
        self.forget_panel(job.id)
        if s.job_id == job.id:
            s.job_id, s.awaiting = None, None

    # ----- uploads -----

    def upload_kind(self, uid: int, low: str) -> Optional[str]:
        s = self.session(uid)
        awaiting = s.awaiting[1] if s.awaiting and s.awaiting[0] == s.job_id else None
        if awaiting == "x" and low.endswith((".plist", ".xml", ".entitlements")):
            return "entitlements"
        if low.endswith(".entitlements"):
            return "entitlements"
        if low.endswith(".plist"):
            return "plist"
        if low.endswith(".cyan"):
            return "cyan"
        if low.endswith(INJECT_EXTS):
            return "files"
        if awaiting == "k" and low.endswith(IMAGE_EXTS):
            return "icon"
        return None

    async def on_document(self, m: Message) -> None:
        uid, doc = m.from_user.id, m.document
        chat = m.chat.id
        name = doc.file_name or "file"
        low = name.lower()
        safe = self.safe_name(name)
        size = doc.file_size or 0
        if low.endswith(".ipa"):
            await self.receive_ipa(m, doc.file_id, safe, size, ui.display_file_name(name))
            return
        src = m.reply_to_message.document if m.reply_to_message is not None else None
        reply_start = (src is not None and (src.file_name or "").lower().endswith(".ipa")
                       and low.endswith(ADDON_EXTS))
        if access.is_group_chat(chat):
            # In a group only the user's own setup there takes files (or a reply to an .ipa starts
            # one); anyone else's files, and files of a kind the bot doesn't take, are ignored.
            async with self.lock(uid):
                job = self.staging_job(uid)
                here = job is not None and self.chat_of(job) == chat
            if not here and not reply_start:
                return
            kind = self.upload_kind(uid, low)
            if kind is None:
                return
            r = m.reply_to_message
            if kind == "icon" and not (here and r is not None and r.message_id == self.panel_id(job)):
                return  # an image is the icon only as their reply to the icon prompt
        kind = self.upload_kind(uid, low)
        if kind is not None:
            # A kind this user may not add is refused before anything is fetched (the replied .ipa too).
            note = self.refused_features(uid, access.features_of_kind(kind), chat)
            if note is not None:
                await self.react(m, "👎")
                await self.notify(m, note)
                return
        if reply_start:
            # Reply to start: a tweak sent as a reply to an .ipa in this chat. A staging job keeps
            # the user's work (the add-on goes to it); otherwise the replied .ipa starts a job first.
            src_name = src.file_name or "app.ipa"
            if not await self.receive_ipa(m, src.file_id, self.safe_name(src_name), src.file_size or 0,
                                          ui.display_file_name(src_name), keep_staging=True):
                return
        kind = self.upload_kind(uid, low)
        if kind is None:
            await self.react(m, "👎")
            note = ui.notice("icon_hint" if low.endswith(IMAGE_EXTS) else "refused_type", name=safe)
            await self.notify(m, note, ui.refused_reply(safe))
            return
        await self.receive_addon(m, kind, doc.file_id, safe, size)

    async def on_photo(self, m: Message) -> None:
        """A photo is the new icon, but only after the Icon button asked for one (in a group: only
        as a reply by that user to their own icon prompt; any other photo there is ignored)."""
        uid, chat = m.from_user.id, m.chat.id
        s = self.session(uid)
        if access.is_group_chat(chat):
            r = m.reply_to_message
            async with self.lock(uid):
                job = self.staging_job(uid)
                ok = (job is not None and self.chat_of(job) == chat and s.awaiting == (job.id, "k")
                      and r is not None and r.message_id == self.panel_id(job))
            if not ok:
                return
        elif not (s.awaiting and s.awaiting[0] == s.job_id and s.awaiting[1] == "k"):
            await self.react(m, "👎")
            await self.notify(m, ui.notice("icon_hint"), ui.refused_reply("photo.jpg"))
            return
        note = self.refused_features(uid, ("icon",), chat)
        if note is not None:
            await self.react(m, "👎")
            await self.notify(m, note)
            return
        photo = m.photo[-1]
        await self.receive_addon(m, "icon", photo.file_id, "photo.jpg", photo.file_size or 0)

    def too_big(self, kind: str, size: int, uid=None, chat=None) -> Optional[int]:
        """The limit size is over (uid's own upload limit; staff and owners: the env's), or None."""
        upload = self.lim(uid, chat).upload if isinstance(uid, int) else self.cfg.max_upload
        limit = plistcheck.MAX_PLIST_BYTES if kind in ("plist", "entitlements") else min(upload, self.cfg.max_upload)
        return limit if size > limit else None

    async def receive_ipa(self, m: Message, file_id: str, safe: str, size: int,
                          shown: Optional[str] = None, keep_staging: bool = False,
                          show_home: bool = True, auto_preset: bool = True) -> Optional[tuple[str, bool]]:
        """safe: the ASCII-safe name, for notices. shown: the readable (Unicode) name kept as
        ipa_name for the panel and the result's file name; the file on disk is always in/app.ipa.

        keep_staging (reply to start): an existing staging job is kept and nothing is downloaded.
        auto_preset: a new job gets the preset for its app, or the default preset (a reply command
        message carries its own setup, so it passes False).
        Returns (job id, created) when the user has a staging job with its .ipa (created: this
        call made it) or a kept staging job (created False); None otherwise.
        """
        uid, chat = m.from_user.id, m.chat.id
        if keep_staging:
            kept = self.staging_job(uid)
            if kept is not None and self.chat_of(kept) == chat:
                return kept.id, False  # the replied .ipa is not needed: the add-on goes to the current job
        other = self.staging_job(uid)
        if other is not None and self.chat_of(other) != chat:
            # One setup per user across chats: theirs is elsewhere. Nothing replaced, nothing fetched.
            await self.react(m, "👎")
            await self.reply(m, ui.notice("setup_elsewhere"))
            return None
        limit = self.too_big("files", size, uid, chat)
        if limit is not None:
            await self.notify(m, ui.notice("too_big", name=safe, size=size, limit=limit))
            return None
        if not self.disk_ok():
            await self.notify(m, ui.notice("low_disk", free_gb=self.free_gb()))
            return None
        async with self.lock(uid):
            busy = self.user_active_job(uid) is not None
            if not busy:
                other = self.staging_job(uid)
                if other is not None and self.chat_of(other) != chat:  # opened meanwhile, elsewhere
                    await self.reply(m, ui.notice("setup_elsewhere"))
                    return None
                kept = other if keep_staging else None
                if kept is not None:
                    return kept.id, False
                if self.staging_full(uid, chat):
                    # A non-staff user at their 'apps at a time' limit: a new .ipa does not replace
                    # the job they are setting up (they discard it first). Nothing is fetched.
                    note = ui.notice("staging_limit", n=self.lim(uid, chat).staging)
                    job = self.staging_job(uid)
                    if job is not None:
                        await self.show(job, self.current_view(job, note))
                    else:
                        await self.reply(m, note)
                    await self.react(m, "👎")
                    return None
                group = access.is_group_chat(chat)
                job = await self.open_job(uid, chat, file_id, shown or safe, size,
                                          thread_id=self.topic(m) if group else None,
                                          reply_to=m.message_id if group else None)
        if busy:
            await self.reply(m, ui.ALREADY_BUSY)
            return None
        ok = await self.download_ipa(uid, job, file_id, safe, size, show_home=show_home,
                                     auto_preset=auto_preset)
        await self.react(m, "👌" if ok else "👎")
        return (job.id, True) if ok else None

    def staging_full(self, uid: int, chat=None) -> bool:
        """A non-staff user's unfinished jobs (the one being set up, queued and running) are at
        their 'apps at a time' limit (staff: no limit). Caller holds the lock.

        The session model keeps one job per user (a queued or running job blocks a new one, and
        a user has one staging job), so a limit above 1 behaves as 1: clamped here, or a second
        .ipa would silently replace the setup being made instead of being refused."""
        lim = self.lim(uid, chat).staging
        if lim <= 0:
            return False
        lim = 1
        n = sum(1 for j in jq.active_jobs(self.cfg.jobs_dir) if j.spec.get("user_id") == uid)
        n += 1 if self.staging_job(uid) is not None else 0
        return n >= lim

    async def open_job(self, uid: int, chat_id, ipa_file_id: str, ipa_name: str, size: int,
                       options: Optional[dict] = None, touched: Optional[list] = None,
                       thread_id: Optional[int] = None, reply_to: Optional[int] = None) -> jq.Job:
        """Replace the user's staging job with a new one waiting for its .ipa. Caller holds the lock.

        The .ipa's Telegram file id is kept in spec["sources"] (for Patch again), never logged.
        In a group: thread_id is the forum topic every message of the job goes to, reply_to the
        user's .ipa message (the panel and a delivery in the group answer it).
        """
        s = self.session(uid)
        old = self.staging_job(uid)
        if old is not None:
            if self.chat_of(old) != chat_id:  # never expected: every path checks first
                raise RuntimeError("a setup in another chat would be replaced")
            await self.discard(old, s)
        job = jq.create(self.cfg.jobs_dir, uid, chat_id)
        s.job_id, s.awaiting, s.view = job.id, None, "home"
        job.spec.update(ipa_name=ipa_name, ipa_size=size, sources={"app.ipa": ipa_file_id})
        if thread_id:
            job.spec["thread_id"] = thread_id
        if reply_to:
            job.spec["reply_to"] = reply_to
        if options:
            job.spec["options"] = opt.clean_options(options)
        if touched:
            job.spec["touched"] = self.clean_touched(touched)
        job.save_spec()
        await self.show(job, ui.View("receiving"))
        return job

    async def download_ipa(self, uid: int, job: jq.Job, file_id: str, safe: str, size: int,
                           show_home: bool = True, auto_preset: bool = False) -> bool:
        """Fetch the job's .ipa into in/app.ipa and read its app card.

        Returns True when the job is still the user's staging job and has its .ipa. On a failed
        download the job is deleted and its panel says so. show_home: bump the Home panel.
        auto_preset: apply the preset remembered for the app's bundle id, else the default preset
        (never for Patch again or a reply command message: they carry their own setup).
        """
        path = job.p("in", "app.ipa")
        ok, info = True, None
        job_id, chat = job.id, job.spec.get("chat_id")
        watch = (lambda before: self.watch_download(uid, job_id, chat, size, before)) if size > 0 else None
        try:
            dl, move, how = await self.fetch(file_id, path, watch)
            log.info("ipa received: mb=%d dl=%.1f move=%.1f (%s)", size // MB, dl, move, how)
        except Exception as e:
            ok = False
            log.warning("ipa download failed: %s", type(e).__name__)
        finally:
            self.downloads.pop(job_id, None)
        if ok:
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(appinfo.read_info, path, self.cfg.max_zip_entries), APPINFO_TIMEOUT)
            except Exception:
                info = None

        async with self.lock(uid):
            s = self.session(uid)
            cur = self.staging_job(uid)
            if cur is None or cur.id != job.id:
                return False  # discarded or replaced while downloading
            if not ok:
                mid = self.panel_id(cur)
                if mid is not None:
                    await self.edit_panel(cur.spec.get("chat_id"), mid,
                                          ui.notice("recv_failed", name=safe), None)
                cur.delete()
                self.forget_panel(cur.id)
                s.job_id, s.awaiting = None, None
                return False
            try:
                real_size = os.path.getsize(path)
            except OSError:
                real_size = size
            cur.spec.update(ipa="app.ipa", ipa_size=real_size, info=info)
            cur.save_spec()
            # presets are private-only: never applied (or even read) for a job in a group
            note = self.auto_preset(s, cur) if auto_preset and not access.is_group_chat(self.chat_of(cur)) else None
            if show_home:
                await self.show(cur, ui.View("home", notice=note), bump=True)
        return True

    @staticmethod
    def canonicalize(path: str) -> int:
        """Check an uploaded plist and rewrite it in place as canonical XML. Returns its key count."""
        with open(path, "rb") as f:
            data = f.read(plistcheck.MAX_PLIST_BYTES + 1)
        d = plistcheck.load_plist_dict(data)
        out = plistcheck.canonical_xml(d)
        # The worker applies the same limit to these bytes (safety.check_plist): refuse now, not later.
        if len(out) > plistcheck.MAX_PLIST_BYTES:
            raise plistcheck.PlistError(f"it's over {plistcheck.MAX_PLIST_BYTES // 1024} KB")
        with open(path, "wb") as f:
            f.write(out)
        return len(d)

    async def receive_addon(self, m: Message, kind: str, file_id: str, safe: str, size: int) -> None:
        uid, chat = m.from_user.id, m.chat.id
        async with self.lock(uid):
            cur = self.staging_job(uid)
            elsewhere = cur is not None and self.chat_of(cur) != chat
        if elsewhere:  # an add-on only ever goes to a setup in the chat it was sent in
            if not access.is_group_chat(chat):
                await self.react(m, "👎")
                await self.reply(m, ui.notice("setup_elsewhere"))
            return
        limit = self.too_big(kind, size, uid, chat)
        if limit is not None:
            await self.react(m, "👎")
            await self.notify(m, ui.notice("too_big", name=safe, size=size, limit=limit))
            return
        if not self.disk_ok():
            await self.notify(m, ui.notice("low_disk", free_gb=self.free_gb()))
            return
        target = safe if kind in ("files", "cyan") else FIXED[kind]
        note = None
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is not None and self.chat_of(job) != chat:
                job = None  # replaced meanwhile by a setup elsewhere
            if job is not None:
                names = list(job.spec.get("files") or []) + list(job.spec.get("cyan") or [])
                if kind in ("files", "cyan"):
                    pend = [n for (jid, n), k in s.pending.items() if jid == job.id and k in ("files", "cyan")]
                    if target in names or target in RESERVED or (job.id, target) in s.pending:
                        note = ui.notice("dup", name=safe)
                    elif len(names) + len(pend) >= self.addon_limit(uid, chat):
                        note = ui.notice("limit", max_files=self.addon_limit(uid, chat))
                elif (job.id, target) in s.pending:
                    note = ui.notice("dup", name=safe)
                if note is not None:
                    await self.show(job, self.current_view(job, note))
                else:
                    s.pending[(job.id, target)] = kind
                    job_id = job.id
                    tmp = job.p("in", f".upload-{secrets.token_hex(6)}")
        if job is None:
            await self.reply(m, ui.ALREADY_BUSY if self.user_active_job(uid) else ui.SEND_IPA_FIRST)
            return
        if note is not None:
            await self.react(m, "👎")
            return

        error, keys = await self.download_addon(kind, file_id, safe, tmp)

        accepted = False
        async with self.lock(uid):
            s.pending.pop((job_id, target), None)
            job = self.staging_job(uid)
            if job is None or job.id != job_id:
                self.remove_quietly(tmp)
                return  # discarded or replaced while downloading
            if error is None:
                error = self.place_addon(job, kind, tmp, target, safe)
            self.remove_quietly(tmp)
            if error is not None:
                code = CODE_OF.get(kind)
                if code is not None and s.awaiting == (job.id, code) and job.spec.get("ipa"):
                    view = ui.View("prompt", prompt_key=code, error=error)  # same as a typed value
                else:
                    view = self.current_view(job, error)
                await self.show(job, view)
            else:
                note = self.store_addon(job, s, kind, target, file_id, keys)
                spec = job.spec
                accepted = True
                if (s.awaiting and s.awaiting[0] == job.id) or not spec.get("ipa"):
                    view = self.current_view(job, note)  # keep a pending prompt (or Receiving) on screen
                else:
                    view = ui.View("home", notice=note)
                await self.show(job, view, bump=True)
        await self.react(m, "👌" if accepted else "👎")

    async def download_addon(self, kind: str, file_id: str, safe: str,
                             tmp: str) -> tuple[Optional[ui.Html], Optional[int]]:
        """Fetch an add-on into tmp (and check a plist). Returns (error notice or None, plist keys)."""
        try:
            await self.fetch(file_id, tmp)
            if kind in ("plist", "entitlements"):
                return None, await asyncio.to_thread(self.canonicalize, tmp)
            return None, None
        except plistcheck.PlistError as e:
            return ui.notice("invalid", input=safe, reason=str(e)), None
        except Exception as e:
            log.warning("%s download failed: %s", kind, type(e).__name__)
            return ui.notice("recv_failed", name=safe), None

    @staticmethod
    def place_addon(job: jq.Job, kind: str, tmp: str, target: str, safe: str) -> Optional[ui.Html]:
        """Move a fetched add-on to in/<target>. Returns an error notice, or None."""
        try:
            os.replace(tmp, job.p("in", target))
            return None
        except OSError as e:
            log.warning("could not store %s: %s", kind, type(e).__name__)
            return ui.notice("recv_failed", name=safe)

    def store_addon(self, job: jq.Job, s: Session, kind: str, target: str, file_id: str,
                    keys: Optional[int]) -> ui.Html:
        """Record an add-on already in in/<target> in the spec (with its file id, for Patch again).

        Returns the 'added'/'replaced' notice. Caller holds the lock.
        """
        spec = job.spec
        if kind == "files" and "thin" not in (spec.get("touched") or []):
            # Injected libraries: Thin to arm64 is on by default (old arm64e slices in tweaks crash
            # on recent iOS) unless the user set Thin by hand in this job.
            o = dict(spec.get("options") or {})
            o["thin"] = True
            spec["options"] = opt.clean_options(o)
        if kind in ("files", "cyan"):
            spec.setdefault(kind, []).append(target)
            note = ui.notice("added", name=target, size=os.path.getsize(job.p("in", target)),
                             kind=KIND_LABEL.get(os.path.splitext(target)[1].lower(), "file"))
        else:
            replaced = bool(spec.get(kind))
            spec[kind] = target
            verb = "replaced" if replaced else "added"
            if kind == "icon":
                note = ui.notice(verb, name=target, kind="icon",
                                 size=os.path.getsize(job.p("in", target)))
            else:
                spec[KEYS_FIELD[kind]] = keys
                note = ui.notice(verb, what=CODE_OF[kind], keys=keys)
            if s.awaiting and s.awaiting == (job.id, CODE_OF[kind]):
                s.awaiting = None
        sources = spec.get("sources")
        if not isinstance(sources, dict):
            sources = spec["sources"] = {}
        sources[target] = file_id
        job.save_spec()
        return note

    async def on_text(self, m: Message) -> None:
        uid = m.from_user.id
        text = m.text or ""
        reaction = None
        names = cmds.tokenize(text, await self.bot_usernames()) if text.lstrip().startswith("/") else None
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is not None and self.chat_of(job) != m.chat.id:
                job = None  # a setup in a group: its prompts are answered there
            aw = s.awaiting
            if (job is not None and aw == (job.id, RENAME) and s.renaming
                    and (names is None or len(names) == 1)):
                # The rename prompt takes the text, even a single '/name' (that is the new name);
                # a message naming several commands can't be a name: it runs as commands.
                reaction = await self.rename_command(s, job, s.renaming, text)
            elif (job is not None and aw == (job.id, PRESET_RENAME) and s.renaming
                    and (names is None or len(names) == 1)):
                reaction = await self.rename_preset(s, job, s.renaming, text)
            elif names is not None:
                pass  # a command message (it wins over an open value prompt); handled below
            elif job is not None and aw == (job.id, PRESET_NAME):
                reaction = await self.save_preset(s, job, text)
            elif job is not None and aw and aw[0] == job.id and aw[1] in opt.VALUE_CODES:
                reaction = await self.answer_value(s, job, aw, text)
        if reaction:
            await self.react(m, reaction)
            return
        if names is not None:
            await self.run_commands(m, names)
            return
        await self.cmd_status(m)

    async def answer_value(self, s: Session, job: jq.Job, aw: tuple, text: str) -> str:
        """The answer to an open value prompt (name, version, bundle id...). Caller holds the
        lock. Returns the reaction for the user's message."""
        uid = job.spec.get("user_id")
        key = opt.VALUE_CODES[aw[1]]
        value = opt.validate_value(key, text)
        refused = self.refused_features(uid, (access.feature_of_option(key),), self.chat_of(job))
        if refused is not None:  # the feature was turned off while the prompt was open
            s.awaiting = None
            await self.show(job, ui.View("details", notice=refused))
            return "👎"
        if value is None:
            reason = opt.explain(key, text) or "it isn't valid"
            err = ui.notice("invalid", input=text, reason=reason)
            await self.show(job, ui.View("prompt", prompt_key=aw[1], error=err))
            return "👎"
        o = dict(job.spec.get("options") or {})
        o[key] = value
        job.spec["options"] = opt.clean_options(o)
        job.save_spec()
        s.awaiting = None
        await self.show(job, ui.View("details"))
        return "👌"

    # ----- reply commands -----

    async def is_multi_command(self, m: Message) -> bool:
        """Filter: m is a command message naming two or more different commands."""
        text = m.text or ""
        if not text.lstrip().startswith("/"):
            return False
        names = cmds.tokenize(text, await self.bot_usernames())
        return names is not None and len(set(names)) > 1

    async def bot_usernames(self) -> tuple:
        """The bot's own usernames (aiogram caches getMe); empty when they can't be read."""
        names = await self.quietly(self.bot.usernames())
        names = tuple(names) if isinstance(names, tuple) else ()
        if names and isinstance(names[0], str):
            self.me_name = names[0]
        return names

    def library_shown(self, uid) -> list[dict]:
        """The user's library as ui shows it: id, name, kind, size and command. Never a file id."""
        return [{"id": it["id"], "name": it["name"], "size": it["size"], "cmd": it["cmd"],
                 "kind": KIND_LABEL.get(os.path.splitext(it["stored_name"])[1].lower(), "file")}
                for it in self.load_library(uid)]

    def listing(self, uid) -> str:
        """The /library reply: library commands, preset commands, option commands, the how-to."""
        feats = self.features_of(uid)
        lib = self.library_shown(uid) if ui.can(feats, "library") else []
        return ui.library_listing(lib, self.presets_shown(uid)[0], features=feats)

    async def cmd_library(self, m: Message) -> None:
        """/library: the owner's library and preset commands and the option commands, with the how-to."""
        uid = m.from_user.id
        note = self.refused_features(uid, ("commands",))
        if note is not None and not self.store.feature_ok(uid, "library"):
            await self.reply(m, note)
            return
        await self.quietly(m.answer(self.listing(uid)))

    async def rename_command(self, s: Session, job: jq.Job, iid: str, text: str) -> str:
        """The rename prompt's answer: a new command name for library item iid.

        Caller holds the lock. Returns the reaction for the user's message.
        """
        uid = job.spec.get("user_id")
        items = self.load_library(uid)
        item = next((it for it in items if it["id"] == iid), None)
        if item is None:
            s.awaiting, s.renaming = None, None
            await self.show(job, ui.View("library"))
            return "👎"
        taken = [it["cmd"] for it in items if it is not item] + [p["cmd"] for p in self.load_presets(uid)[0]]
        new, problem = cmds.check_rename(text, taken)
        if new is None:
            err = ui.notice(f"cmd_{problem}", input=text)  # cmd_bad, cmd_reserved or cmd_taken
            await self.show(job, ui.View("rename", prompt_key=iid, error=err))
            return "👎"
        if new != item["cmd"]:
            item["cmd"] = new
            if not self.save_library(uid, items):
                await self.show(job, ui.View("rename", prompt_key=iid))
                await self.quietly(self.bot.send_message(job.spec.get("chat_id"), ui.LIB_UPDATE_FAILED_ALERT))
                return "👎"
        s.awaiting, s.renaming = None, None
        await self.show(job, ui.View("library", notice=ui.notice("cmd_renamed", name=item["name"], cmd=new)))
        return "👌"

    async def run_commands(self, m: Message, names: list[str]) -> None:
        """A command message: library tweaks and options for a job (see README, Reply commands).

        As a reply to an .ipa (and no staging job): a job from that .ipa gets everything named and
        starts at once, unless something named is unknown or can't be used, which the panel says.
        With a staging job: everything named goes to it; it starts only when /go is named too.
        A start waits for the .ipa and anything already on its way (wait_until_ready). The bot's
        own commands inside a list do nothing and block a start (on_text gets every message naming
        two or more commands, ahead of the Command handlers). Otherwise the user gets the /library
        listing. The lock is never held across a download.
        """
        uid = m.from_user.id
        src = m.reply_to_message.document if m.reply_to_message is not None else None
        replied_ipa = src is not None and (src.file_name or "").lower().endswith(".ipa")
        async with self.lock(uid):
            busy = self.user_active_job(uid) is not None
            staged = self.staging_job(uid)
            has_staging = staged is not None
            elsewhere = has_staging and self.chat_of(staged) != m.chat.id
        if busy:
            await self.reply(m, ui.ALREADY_BUSY)
            return
        if elsewhere:  # one setup per user: theirs is in a group
            await self.reply(m, ui.notice("setup_elsewhere"))
            return
        if not has_staging and not replied_ipa:
            await self.reply(m, self.listing(uid))
            return
        # Everything named must be allowed, checked before anything is fetched (the replied .ipa too).
        refused = self.refused_features(uid, self.command_features(uid, names))
        if refused is not None:
            await self.react(m, "👎")
            await self.notify(m, refused)
            return
        want_go = "go" in names
        if has_staging:
            async with self.lock(uid):
                job = self.staging_job(uid)
                job_id = job.id if job is not None else None
                if job is not None and not job.spec.get("ipa"):
                    # Still receiving: this message is the job's setup, so the preset auto-apply
                    # on arrival (download_ipa) leaves it alone.
                    job.spec["own_setup"] = True
                    job.save_spec()
            auto = want_go
        else:
            # Reply to start: the replied .ipa starts a job (a staging job opened meanwhile is kept).
            src_name = src.file_name or "app.ipa"
            got = await self.receive_ipa(m, src.file_id, self.safe_name(src_name), src.file_size or 0,
                                         ui.display_file_name(src_name), keep_staging=True, show_home=False,
                                         auto_preset=False)
            if got is None:
                return
            job_id, created = got
            auto = created or want_go
        if job_id is None:
            await self.reply(m, self.listing(uid))
            return

        library = self.load_library(uid)
        presets, default = self.load_presets(uid)
        by_cmd = {it["cmd"]: it for it in library}
        by_preset = {p["cmd"]: p for p in presets}
        unknown, alone, wanted_items, option_cmds, seen = [], [], [], [], set()
        preset_cmds, gone_presets = [], []
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            if n == "go":
                continue
            if n in cmds.OPTION_COMMANDS:
                option_cmds.append(n)
            elif n in cmds.BASE_COMMANDS:
                alone.append(n)  # /start, /cancel, /library ...: only on their own, never inside a list
            elif n in by_cmd:
                wanted_items.append((n, by_cmd[n]))
            elif n in by_preset:
                preset_cmds.append((n, by_preset[n]))
            else:
                unknown.append(n)
        # A preset expands to its options (below) and its library items (each once, by id). One whose
        # items are no longer all in the library is named as failed: no instant start.
        wanted_ids = {item["id"] for _, item in wanted_items}
        for n, p in preset_cmds:
            found, gone = self.preset_items(uid, presets, default, p, library)
            if gone:
                gone_presets.append(n)
            for item in found:
                if item["id"] not in wanted_ids:
                    wanted_ids.add(item["id"])
                    wanted_items.append((item["cmd"], item))

        applied, failed, problems, no_bundle = [], list(gone_presets), [], False
        to_fetch, coming = [], []
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is None or job.id != job_id:
                return  # discarded or replaced meanwhile
            if s.awaiting and s.awaiting[0] == job.id:
                s.awaiting, s.renaming = None, None
            spec = job.spec
            o = dict(spec.get("options") or {})
            touched = self.clean_touched(spec.get("touched"))
            for n, p in preset_cmds:
                o.update(p["options"])  # its per-app values were never saved: the job keeps its own
                for k in self.clean_touched(p["touched"]):
                    # The preset's hand-set choices, offs included (toggles are stored only when
                    # on), as the preset's apply button gives them.
                    if k in p["options"]:
                        o[k] = p["options"][k]
                    else:
                        o.pop(k, None)
                    if k not in touched:
                        touched.append(k)
                if n not in failed:
                    applied.append(n)
            for n in option_cmds:
                key = cmds.option_key(n)
                if n == cmds.RANDOM_ID:
                    info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
                    value = ui.random_bundle_id(info.get("bundle_id"))
                    if value is None:
                        no_bundle = True
                        continue
                    o["bundle_id"] = value
                else:
                    o[key] = True
                    if key not in touched:
                        touched.append(key)  # named by the user: an added tweak leaves it as is
                applied.append(n)
            spec["options"] = opt.clean_options(o)
            spec["touched"] = touched
            job.save_spec()
            in_job = list(spec.get("files") or []) + list(spec.get("cyan") or [])
            for n, item in wanted_items:
                if item["stored_name"] in in_job:
                    applied.append(n)  # already in this job: nothing to fetch
                    continue
                if (job.id, item["stored_name"]) in s.pending:
                    # On its way already (the same message sent twice, or the ➕ button): not a
                    # duplicate; a start waits for it and checks that it arrived.
                    applied.append(n)
                    coming.append((n, item["stored_name"]))
                    continue
                note = self.library_reserve(s, job, item)
                if note is not None:
                    problems.append(note)
                else:
                    to_fetch.append((n, item))

        owned = {item["stored_name"] for _, item in to_fetch}
        try:
            for n, item in to_fetch:
                state, _ = await self.fetch_library_now(uid, job, item)
                owned.discard(item["stored_name"])
                if state == "gone":
                    return  # discarded or replaced meanwhile
                (applied if state == "ok" else failed).append(n)
        finally:
            s = self.session(uid)
            for name in owned:  # reservations not handled (the job went away): release them
                s.pending.pop((job.id, name), None)

        # The same reason for every item (low disk, the add-on limit) is said once, and a few at most.
        problems = list(dict.fromkeys(problems))
        if len(problems) > MAX_PROBLEMS:
            problems = problems[:MAX_PROBLEMS] + [ui.notice("more", n=len(problems) - MAX_PROBLEMS)]
        trouble = bool(unknown or alone or failed or no_bundle or problems)

        def notes_now() -> list:
            notes = []
            if applied:
                notes.append(ui.notice("cmd_applied", names=applied))
            if unknown:
                notes.append(ui.notice("cmd_unknown", names=unknown))
            if alone:
                notes.append(ui.notice("cmd_alone", names=alone))
            if failed:
                notes.append(ui.notice("cmd_failed", names=failed))
            if no_bundle:
                notes.append(ui.notice("cmd_no_bundle"))
            return notes + problems

        if auto and not trouble:
            # Start once the .ipa and everything on its way have arrived (never holding the lock).
            if not await self.wait_until_ready(uid, job_id, notes_now()):
                return  # discarded, replaced or started meanwhile
        async with self.lock(uid):
            s = self.session(uid)
            job = self.staging_job(uid)
            if job is None or job.id != job_id:
                return
            in_job = set(job.spec.get("files") or []) | set(job.spec.get("cyan") or [])
            lost = [n for n, target in coming if target not in in_job and (job.id, target) not in s.pending]
            if lost:  # the other fetch of it failed
                for n in lost:
                    applied.remove(n)
                failed.extend(lost)
                trouble = True
            notes = notes_now()
            ready = bool(job.spec.get("ipa")) and not any(jid == job.id for jid, _ in s.pending)
            if auto and trouble:
                notes.append(ui.notice("cmd_not_started"))
            elif auto and not ready:
                notes.append(ui.notice("cmd_still_receiving"))  # waited long enough: nothing is wrong
            note = ui.Html("\n".join(notes)) if notes else None
            if auto and not trouble and ready:
                start_note = ui.notice("cmd_starting", names=applied) if applied else None
                alert, _ = await self.start_job(s, job, start_note)
                if job.state == jq.QUEUED:
                    reaction = "👌"
                else:
                    if alert == ui.ALREADY_BUSY:
                        await self.reply(m, alert)
                    reaction = "👎"  # otherwise start_job's panel says why (queue full, low disk)
            else:
                s.view = "home"
                await self.show(job, self.current_view(job, note), bump=True)
                reaction = "👎" if trouble else "👌"
        await self.react(m, reaction)

    def command_features(self, uid: int, names: list[str]) -> set:
        """The features a command message needs: commands, and whatever each name adds."""
        used = {"commands"}
        library = {it["cmd"]: it for it in self.load_library(uid)}
        presets = {p["cmd"]: p for p in self.load_presets(uid)[0]}
        for n in names:
            if n in cmds.OPTION_COMMANDS:
                code = access.feature_of_option(cmds.option_key(n))
                if code:
                    used.add(code)
            elif n in library:
                used.add("library")
                used |= access.features_of_kind(library[n]["kind"])
            elif n in presets:
                used |= self.preset_features(presets[n], list(library.values()))
        return used

    async def wait_until_ready(self, uid: int, job_id: str, notes: list) -> bool:
        """A starting command message: wait (up to COMMANDS_WAIT_SEC) until the job has its .ipa
        and nothing else is on its way. The panel says so while it waits.

        Returns False when the job was discarded, replaced or started meanwhile, else True (ready,
        or waited long enough: the caller checks which). The lock is never held while sleeping.
        """
        deadline = time.monotonic() + COMMANDS_WAIT_SEC
        said = False
        while True:
            async with self.lock(uid):
                s = self.session(uid)
                job = self.staging_job(uid)
                if job is None or job.id != job_id:
                    return False
                if job.spec.get("ipa") and not any(jid == job.id for jid, _ in s.pending):
                    return True
                if time.monotonic() >= deadline:
                    return True
                if not said:
                    note = ui.Html("\n".join(notes + [ui.notice("cmd_waiting")]))
                    s.view = "home"
                    await self.show(job, self.current_view(job, note), bump=True)
                    said = True
            await asyncio.sleep(self.wait_poll)

    # ----- buttons -----

    async def on_button(self, q: CallbackQuery) -> None:
        answer, alert = None, False
        holder, token = None, None
        if q.message is not None and access.is_group_chat(q.message.chat.id):
            # In a group a panel edit may wait seconds for the group's slot: the press is answered
            # before that wait (answer_early), with its alert when it has one.
            holder = {"q": q, "done": False}
            token = CB_ANSWER.set(holder)
        try:
            answer, alert = await self.press(q)
        except Exception:
            log.exception("button handling failed")
        finally:
            if token is not None:
                CB_ANSWER.reset(token)
        if holder is not None:
            if holder["done"]:
                return  # answered early
            holder["done"] = True  # a task started by the press must not answer it again
        try:
            if answer:
                await q.answer(answer, show_alert=alert)
            else:
                await q.answer()
        except Exception:
            pass

    def resolve(self, uid: int, tag: str, chat_id) -> Optional[jq.Job]:
        for job in (self.staging_job(uid), self.user_active_job(uid)):
            if (job is not None and ui.tag_of(job.id) == tag and job.spec.get("user_id") == uid
                    and job.spec.get("chat_id") == chat_id):
                return job
        return None

    async def press(self, q: CallbackQuery) -> tuple[Optional[str], bool]:
        parsed = ui.parse_cb(q.data)
        if parsed is None:
            return None, False
        tag, verb, args = parsed
        uid = q.from_user.id
        msg = q.message
        chat_id = msg.chat.id if msg is not None else uid
        group = access.is_group_chat(chat_id)
        if verb == "ra":  # Patch again: its job is gone (done/failed); the tag names the user's recipe
            if group:
                return ui.PRIVATE_ONLY_ALERT, True  # private-only (the button is never shown in a group)
            answer = await self.patch_again(uid, tag, chat_id)
            if answer == ui.AGAIN_STALE_ALERT and isinstance(msg, Message) and chat_id == uid:
                await self.quietly(self.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=msg.message_id, reply_markup=None))
            return (answer, True) if answer is not None else (None, False)
        async with self.lock(uid):
            job = self.resolve(uid, tag, chat_id)
            if job is not None:
                return await self.do_verb(self.session(uid), job, verb, args)
        if group:
            # Someone else's panel (or a crafted press naming their job): an alert, nothing changes.
            other = self.job_in_chat(tag, chat_id)
            if other is not None and other.spec.get("user_id") != uid:
                owner = other.spec.get("user_id")
                return ui.owner_only_alert((self.store.users.get(owner) or {}).get("name")), True
            return ui.STALE_ALERT, True
        if isinstance(msg, Message) and chat_id == uid:  # only in the presser's own private chat
            await self.quietly(self.bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=msg.message_id, reply_markup=None))
        return ui.STALE_ALERT, True

    def job_in_chat(self, tag: str, chat_id) -> Optional[jq.Job]:
        """The unfinished job (staging, queued, running) of this tag whose panel is in chat_id."""
        for job in jq.all_jobs(self.cfg.jobs_dir):
            if (ui.tag_of(job.id) == tag and job.spec.get("chat_id") == chat_id
                    and job.state in (jq.STAGING,) + tuple(jq.ACTIVE_STATES)):
                return job
        return None

    async def do_verb(self, s: Session, job: jq.Job, verb: str,
                      args: list[str]) -> tuple[Optional[str], bool]:
        """Run one button press on a job that belongs to the caller. Caller holds the lock."""
        spec = job.spec
        names = list(spec.get("files") or []) + list(spec.get("cyan") or [])
        if not ui.valid_args(verb, args, len(names)):
            return None, False
        progress_verb = verb in ("k", "k!") or (verb == "p" and args == ["q"])
        if job.state in jq.ACTIVE_STATES:
            if not progress_verb:
                if job.state == jq.RUNNING:
                    return ui.ALREADY_RUNNING_TOAST, False
                return ui.ALREADY_QUEUED_TOAST, False
            if job.cancel_requested():
                await self.show(job, ui.View("cancelling"))
            elif verb == "k":
                await self.show(job, ui.View("kill"))
            elif verb == "k!":
                job.request_cancel()
                await self.show(job, ui.View("cancelling"))
            else:
                await self.show(job, self.progress_view(job))
            return None, False
        if progress_verb:  # a staging job: nothing to cancel yet
            await self.show(job, ui.View("home"))
            return None, False
        codes = self.verb_features(verb, args)
        chat = self.chat_of(job)
        refused = self.refused_features(spec.get("user_id"), codes, chat)
        if refused is not None:
            # A button this user may not use (hidden on the panel; an old panel or a crafted press;
            # in a group: a private-only one).
            alert = self.refused_alert(spec.get("user_id"), codes, chat)
            await self.answer_early(alert, True)  # in a group, before the edit waits for its slot
            await self.show(job, self.current_view(job, refused))
            return alert, True

        if verb == "p":
            s.awaiting = None
            await self.show(job, ui.View(PAGES[args[0]]))
        elif verb == "t":
            code, on = args
            key = opt.SHORT[code]
            o = dict(spec.get("options") or {})
            if on == "1":
                o[key] = True
            else:
                o.pop(key, None)
            spec["options"] = opt.clean_options(o)
            touched = [k for k in (spec.get("touched") or []) if isinstance(k, str)]
            if key not in touched:
                touched.append(key)  # set by hand: an added tweak no longer turns Thin on
            spec["touched"] = touched
            job.save_spec()
            await self.show(job, ui.View("adv" if code == "i" else "opts"))
        elif verb == "c":
            level = int(args[0])
            o = dict(spec.get("options") or {})
            if level == opt.COMPRESS_DEFAULT:
                o.pop("compress", None)
            else:
                o["compress"] = level
            spec["options"] = opt.clean_options(o)
            job.save_spec()
            await self.show(job, ui.View("adv"))
        elif verb in ("v", "u"):
            s.awaiting = (job.id, args[0])
            await self.show(job, ui.View("prompt", prompt_key=args[0]))
        elif verb == "clr":
            code = args[0]
            if code in opt.VALUE_CODES:
                o = dict(spec.get("options") or {})
                o.pop(opt.VALUE_CODES[code], None)
                spec["options"] = opt.clean_options(o)
            else:
                key = KEY_OF[code]
                name = spec.get(key)
                if name == FIXED[key]:
                    self.remove_quietly(job.p("in", name))
                spec[key] = None
                if key in KEYS_FIELD:
                    spec.pop(KEYS_FIELD[key], None)
            job.save_spec()
            from_files = s.view == "files"
            s.awaiting = None
            await self.show(job, ui.View("files" if from_files else ("adv" if code in "lx" else "details")))
        elif verb == "rm":
            i, want = int(args[0]), args[1]
            name = names[i]
            if ui.h4(name) == want and self.safe_in_name(name):
                n_files = len(spec.get("files") or [])
                lst = spec["files"] if i < n_files else spec["cyan"]
                lst.remove(name)
                job.save_spec()
                self.remove_quietly(job.p("in", name))
            await self.show(job, ui.View("files"))
        elif verb == "sv":  # keep add-on i in the user's library (same index+hash binding as rm)
            i, want = int(args[0]), args[1]
            name = names[i]
            note = None
            if ui.h4(name) == want and self.safe_in_name(name):
                note, alert = self.save_to_library(job, i, name)
                if alert is not None:
                    await self.show(job, ui.View("files"))
                    return alert, True
            await self.show(job, ui.View("files", notice=note))
        elif verb == "lb":  # add a library item to this job
            s.awaiting = None
            found, note = self.library_add(s, job, args[0])
            if not found:
                await self.show(job, ui.View("library"))
                return ui.LIB_STALE_ALERT, True
            if note is not None:
                await self.show(job, ui.View("library", notice=note))
            else:
                s.view = "home"
                await self.show(job, self.current_view(job))  # Home (or Receiving) while it arrives
        elif verb == "lr":  # forget a library item (no confirm: the job keeps its own copy)
            found, note = self.library_remove(spec.get("user_id"), args[0])
            if not found or note is None:
                await self.show(job, ui.View("library"))
                return (ui.LIB_STALE_ALERT if not found else ui.LIB_UPDATE_FAILED_ALERT), True
            view = "library" if self.load_library(spec.get("user_id")) else "home"
            await self.show(job, ui.View(view, notice=note))
        elif verb == "lc":  # rename a library item's command: the prompt takes the next text
            item = next((it for it in self.load_library(spec.get("user_id")) if it["id"] == args[0]), None)
            if item is None:
                await self.show(job, ui.View("library"))
                return ui.LIB_STALE_ALERT, True
            s.awaiting, s.renaming = (job.id, RENAME), item["id"]
            await self.show(job, ui.View("rename", prompt_key=item["id"]))
        elif verb == "ps":  # save as preset: the name prompt takes the next text
            s.awaiting, s.renaming = (job.id, PRESET_NAME), None
            await self.show(job, ui.View("preset_name"))
        elif verb in ("pa", "pd", "px", "pr"):
            return await self.preset_verb(s, job, verb, args[0])
        elif verb == "rb":  # random bundle-id suffix on the app's own bundle id
            info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
            value = ui.random_bundle_id(info.get("bundle_id"))
            if value is None:
                return ui.RB_UNKNOWN_ALERT, True
            o = dict(spec.get("options") or {})
            o["bundle_id"] = value
            spec["options"] = opt.clean_options(o)
            job.save_spec()
            s.awaiting = (job.id, "b")  # the prompt stays: tap again for a new suffix, or type one
            await self.show(job, ui.View("prompt", prompt_key="b"))
        elif verb == "x":
            s.awaiting = None
            await self.show(job, ui.View("discard"))
        elif verb == "x!":
            await self.discard(job, s)
        elif verb == "go":
            return await self.start_job(s, job)
        elif verb == "ra!":  # confirmed: replace this staging job with the last job's setup
            uid = spec.get("user_id")
            recipe = self.load_recipe(uid)
            if recipe is None:
                await self.show(job, ui.View("home"))
                return ui.AGAIN_STALE_ALERT, True
            if not self.disk_ok():
                await self.show(job, ui.View("home", notice=ui.notice("low_disk", free_gb=self.free_gb())))
                return None, False
            refused = self.refused_features(uid, self.recipe_features(recipe))
            if refused is not None:
                await self.show(job, ui.View("home", notice=refused))
                return None, False
            over = self.recipe_over_limits(uid, recipe)
            if over is not None:
                return over, True
            await self.begin_again(uid, spec.get("chat_id"), recipe)
        return None, False

    @staticmethod
    def verb_features(verb: str, args: list[str]) -> tuple:
        """The features a panel button needs (clearing or removing something never needs one)."""
        if verb == "t":
            return (access.feature_of_option(opt.SHORT[args[0]]),)
        if verb == "c":
            return ("advanced",)
        if verb in ("v", "rb"):
            return ("edits",)
        if verb == "u":
            return ({"k": "icon", "l": "plists", "x": "plists"}.get(args[0], "edits"),)
        if verb == "p" and args[0] == "b":
            return ("library",)
        if verb == "p" and args[0] == "s":
            return ("presets",)
        if verb in ("sv", "lb", "lr", "lc"):
            return ("library",)
        if verb in ("ps", "pa", "pd", "px", "pr"):
            return ("presets",)
        if verb == "ra!":
            return ("again",)
        return ()

    async def start_job(self, s: Session, job: jq.Job,
                        note: Optional[ui.Html] = None) -> tuple[Optional[str], bool]:
        """Queue a staging job. Caller holds the user lock (taken before the enqueue lock).

        note: shown on the Queued panel (a command message names what it started with)."""
        uid = job.spec.get("user_id")
        if not job.spec.get("ipa") or any(jid == job.id for jid, _ in s.pending):
            await self.show(job, ui.View("home"))
            return None, False
        full = low = busy = False
        refused: Optional[tuple[ui.Html, str]] = None
        chat = self.chat_of(job)
        async with self.enqueue_lock:
            n = len(jq.active_jobs(self.cfg.jobs_dir))
            lim = self.lim(uid, chat)
            staff = self.store.is_staff(uid)
            if self.user_active_job(uid) is not None:
                busy = True
            else:
                refused = self.queue_refusal(uid, job, staff, lim)
            if busy or refused is not None:
                pass
            elif n >= min(lim.queue, self.cfg.max_queue):
                full = True
            elif not self.disk_ok():
                low = True
            else:
                job.spec["options"] = opt.clean_options(job.spec.get("options") or {})
                job.spec["priority"] = lim.priority  # staff jobs run first (jq.next_queued)
                job.save_spec()
                job.set_status(jq.QUEUED)
                try:
                    self.store.count_job(uid)
                except Exception as e:
                    log.error("could not count a job: %s", type(e).__name__)
        if refused is not None:
            note, alert = refused
            await self.answer_early(alert, True)  # in a group, before the edit waits for its slot
            await self.show(job, ui.View("home", notice=note))
            return alert, True
        if not (busy or full or low) and not access.is_group_chat(chat):
            # Patch again is private-only: a group job leaves the user's private recipe as it is.
            self.save_recipe(uid, self.build_recipe(job))
        if busy:
            return ui.ALREADY_BUSY, True
        if full:
            alert = ui.queue_full_alert(n, min(lim.queue, self.cfg.max_queue))
            await self.answer_early(alert, True)  # in a group, before the edit waits for its slot
            await self.show(job, ui.View("home", notice=ui.notice("queue_full")))
            return alert, True
        if low:
            await self.show(job, ui.View("home", notice=ui.notice("low_disk", free_gb=self.free_gb())))
            return None, False
        s.awaiting = None
        if s.job_id == job.id:
            s.job_id = None
        await self.show(job, ui.View("queued", notice=note))
        self.track(job.id)
        return None, False

    def queue_refusal(self, uid: int, job: jq.Job, staff: bool,
                      lim: access.Limits) -> Optional[tuple[ui.Html, str]]:
        """Why this job may not be queued now (maintenance, a feature, the daily limit), as
        (panel notice, alert); None when it may. Owners are never refused here."""
        if self.store.is_owner(uid):
            return None
        st = self.store.settings
        if st["maintenance"]["on"] and not staff:
            text = st["maintenance"]["text"]
            return ui.notice("maintenance", text=text), ui.refusal_alert("maintenance", text=text)
        g = self.group_of(self.chat_of(job))
        missing = (self.store.missing_features(uid, job.spec, g) if g is not None
                   else self.store.missing_features(uid, job.spec))
        if missing:
            return (ui.notice("feature_off", features=missing),
                    ui.refusal_alert("feature_off", features=missing))
        if not staff:
            # The tier's size and add-on limits again: Patch again and an unknown upload size
            # (file_size 0) reach here without the upload-time check.
            spec = job.spec
            n_add = len(spec.get("files") or []) + len(spec.get("cyan") or [])
            if n_add > lim.addons:
                return (ui.notice("addon_limit", max_files=lim.addons),
                        ui.refusal_alert("addon_limit", max_files=lim.addons))
            for name in ["app.ipa"] + list(spec.get("files") or []) + list(spec.get("cyan") or []):
                try:
                    size = os.path.getsize(job.p("in", name)) if self.safe_in_name(name) else 0
                except OSError:
                    size = 0
                if size > lim.upload:
                    shown = str(spec.get("ipa_name") or "app.ipa") if name == "app.ipa" else name
                    return (ui.notice("too_big", name=self.safe_name(shown), size=size, limit=lim.upload),
                            OVER_UPLOAD_ALERT)
        if lim.daily > 0 and self.store.jobs_today(uid) >= lim.daily:
            now = self.store.now()
            return (ui.notice("daily_limit", limit=lim.daily, now=now),
                    ui.refusal_alert("daily_limit", limit=lim.daily, now=now))
        return None

    # ---------- Patch again ----------

    def recipe_path(self, uid: int) -> str:
        return os.path.join(self.cfg.jobs_dir, RECIPES, f"{int(uid)}.json")

    def build_recipe(self, job: jq.Job) -> Optional[dict]:
        """What Patch again needs from a queued job: file ids of its .ipa and add-ons, its options.

        Only files still in the spec count (removed or replaced ones are not in it any more).
        None when the .ipa's file id is unknown.
        """
        spec = job.spec
        src = spec.get("sources") if isinstance(spec.get("sources"), dict) else {}
        ipa_id = src.get("app.ipa")
        if not isinstance(ipa_id, str) or not ipa_id or spec.get("ipa") != "app.ipa":
            return None
        def on_disk(name: str) -> int:
            # Every size the recipe keeps is the real one (Patch again checks it against the
            # user's upload limit before anything is fetched again); 0 when unknown.
            try:
                return os.path.getsize(job.p("in", name))
            except OSError:
                return 0

        items = []
        for kind in ("files", "cyan"):
            for name in spec.get(kind) or []:
                if self.safe_in_name(name) and isinstance(src.get(name), str) and src.get(name):
                    items.append({"kind": kind, "name": name, "file_id": src[name], "size": on_disk(name)})
        for kind, fixed in FIXED.items():
            if spec.get(kind) == fixed and isinstance(src.get(fixed), str) and src.get(fixed):
                items.append({"kind": kind, "name": fixed, "file_id": src[fixed], "size": on_disk(fixed)})
        size = spec.get("ipa_size")
        size = size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else on_disk("app.ipa")
        return {"user_id": spec.get("user_id"), "job_id": job.id, "saved": time.time(),
                "ipa": {"file_id": ipa_id, "name": str(spec.get("ipa_name") or "app.ipa")[:256],
                        "size": size},
                "options": opt.clean_options(spec.get("options") or {}),
                "touched": self.clean_touched(spec.get("touched")), "items": items}

    @classmethod
    def write_private(cls, path: str, data, what: str) -> bool:
        """Write data as JSON to path atomically, mode 0600 (folder 0700). False on failure."""
        tmp = f"{path}.{secrets.token_hex(4)}.tmp"
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except (OSError, TypeError, ValueError) as e:
            log.warning("could not save the %s: %s", what, type(e).__name__)
            cls.remove_quietly(tmp)
            return False

    def save_recipe(self, uid: int, recipe: Optional[dict]) -> None:
        """Keep one recipe per user (the latest): written atomically, mode 0600. None removes it."""
        path = self.recipe_path(uid)
        if recipe is None:
            self.remove_quietly(path)
            return
        self.write_private(path, recipe, "Patch again recipe")

    def load_recipe(self, uid: int) -> Optional[dict]:
        """The user's recipe if it is there, well-formed and under RECIPE_TTL old; else None."""
        try:
            with open(self.recipe_path(uid), encoding="utf-8") as f:
                r = json.loads(f.read(RECIPE_MAX_BYTES + 1))
        except (OSError, ValueError):
            return None

        def fid(x) -> bool:
            return isinstance(x, str) and 0 < len(x) <= 512

        try:
            ipa, items, saved = r["ipa"], r["items"], float(r["saved"])
            if (r.get("user_id") != uid or not jq.is_job_id(str(r.get("job_id")))
                    or not 0 <= time.time() - saved < RECIPE_TTL
                    or not isinstance(ipa, dict) or not fid(ipa.get("file_id"))
                    or not isinstance(ipa.get("name"), str) or not isinstance(items, list)
                    or len(items) > self.cfg.max_files + len(FIXED)):
                return None
            size = ipa.get("size")
            size = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0
            clean, seen = [], set()
            for it in items:
                kind, name = it["kind"], it["name"]
                if (kind not in RECIPE_KINDS or not fid(it.get("file_id")) or not self.safe_in_name(name)
                        or name in seen or (kind in FIXED) != (name in RESERVED)
                        or (kind in FIXED and name != FIXED[kind])):
                    return None
                seen.add(name)
                isize = it.get("size")  # missing in a recipe from before sizes were kept: unknown
                isize = isize if isinstance(isize, int) and not isinstance(isize, bool) and isize >= 0 else 0
                clean.append({"kind": kind, "name": name, "file_id": it["file_id"], "size": isize})
            if sum(1 for it in clean if it["kind"] in ("files", "cyan")) > self.cfg.max_files:
                return None
            options = opt.clean_options(r.get("options") or {})
            # A recipe from before spec["touched"] existed: its options are the user's final
            # choice, so the restore must not turn Thin on when it re-adds a tweak.
            touched = self.clean_touched(r["touched"]) if "touched" in r else ["thin"]
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        return {"job_id": r["job_id"], "ipa": {"file_id": ipa["file_id"], "name": ipa["name"], "size": size},
                "options": options, "touched": touched, "items": clean}

    @staticmethod
    def clean_touched(raw) -> list:
        """The option keys a user set by hand (spec["touched"]): known keys only, no repeats."""
        known = set(opt.SHORT.values())
        out = []
        for k in raw if isinstance(raw, list) else []:
            if isinstance(k, str) and k in known and k not in out:
                out.append(k)
        return out

    @staticmethod
    def n_addons(job: jq.Job) -> int:
        spec = job.spec
        return (len(spec.get("files") or []) + len(spec.get("cyan") or [])
                + sum(1 for k in FIXED if spec.get(k)))

    async def patch_again(self, uid: int, tag: str, chat_id) -> Optional[str]:
        """The Patch again button of a finished job. Returns an alert text, or None."""
        if chat_id != uid:
            return ui.STALE_ALERT
        async with self.lock(uid):
            recipe = self.load_recipe(uid)
            if recipe is None or ui.tag_of(recipe["job_id"]) != tag:
                return ui.AGAIN_STALE_ALERT
            alert = (self.refused_alert(uid, ("again",) + tuple(self.recipe_features(recipe)))
                     or self.recipe_over_limits(uid, recipe))
            if alert is not None:
                return alert
            if self.user_active_job(uid) is not None:
                return ui.ALREADY_BUSY
            old = self.staging_job(uid)
            if old is not None and self.chat_of(old) != chat_id:
                return ui.SETUP_ELSEWHERE_ALERT  # one setup per user: theirs is in a group
            if not self.disk_ok():
                note = ui.notice("low_disk", free_gb=self.free_gb())
                if old is not None:
                    await self.show(old, self.current_view(old, note), bump=True)
                else:
                    await self.quietly(self.bot.send_message(chat_id, note))
                return None
            if old is not None and old.id in self.restoring:
                # A double tap (or a tap during the restore): that job already is this recipe.
                await self.show(old, self.current_view(old), bump=True)
                return None
            if old is not None and not old.spec.get("ipa"):
                return ui.AGAIN_RECEIVING_ALERT  # its .ipa is on the way; a confirm view can't stay up
            if old is not None and (self.n_addons(old) > 0
                                    or any(jid == old.id for jid, _ in self.session(uid).pending)):
                await self.show(old, ui.View("again"), bump=True)  # confirm first: ra! replaces it
                return None
            await self.begin_again(uid, chat_id, recipe)
        return None

    def recipe_over_limits(self, uid: int, recipe: dict) -> Optional[str]:
        """An alert when a Patch again recipe is over uid's own add-on limit, or its .ipa or any
        add-on is over uid's upload limit (checked before anything is fetched again)."""
        if self.store.is_staff(uid):
            return None
        lim = self.lim(uid)
        n_add = sum(1 for it in recipe.get("items") or [] if it["kind"] in ("files", "cyan"))
        if n_add > lim.addons:
            return ui.refusal_alert("addon_limit", max_files=lim.addons)
        if not 0 < (recipe.get("ipa") or {}).get("size", 0) <= lim.upload:
            return OVER_UPLOAD_ALERT  # an unknown size (0) counts as over for non-staff
        if any(self.item_over(uid, it) for it in recipe.get("items") or []):
            return OVER_UPLOAD_ALERT
        return None

    def item_over(self, uid: int, it: dict) -> bool:
        """A recipe add-on uid may not fetch again: over their upload limit (a plist: its own
        cap), or of unknown size (0) for non-staff."""
        size = it.get("size") or 0
        if self.store.is_staff(uid):
            return self.too_big(it["kind"], size, uid) is not None
        return size <= 0 or self.too_big(it["kind"], size, uid) is not None

    @staticmethod
    def recipe_features(recipe: dict) -> set:
        """The features a Patch again recipe would give its job (its add-ons and options)."""
        spec: dict = {"options": recipe.get("options") or {}, "touched": recipe.get("touched") or []}
        for it in recipe.get("items") or []:
            if it["kind"] in ("files", "cyan"):
                spec.setdefault(it["kind"], []).append(it["name"])
            else:
                spec[it["kind"]] = it["name"]
        return access.features_used(spec)

    async def begin_again(self, uid: int, chat_id, recipe: dict) -> None:
        """Open a new staging job from a recipe and start re-fetching its files. Caller holds the lock."""
        ipa = recipe["ipa"]
        job = await self.open_job(uid, chat_id, ipa["file_id"], ipa["name"], ipa["size"],
                                  options=recipe["options"], touched=recipe.get("touched"))
        s = self.session(uid)
        for it in recipe["items"]:
            s.pending[(job.id, it["name"])] = it["kind"]  # Start waits until they are all back
        self.restoring.add(job.id)
        task = asyncio.create_task(self.restore(uid, job, recipe))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def restore(self, uid: int, job: jq.Job, recipe: dict) -> None:
        """Re-fetch the recipe's .ipa and add-ons into job, then show Home. Never auto-starts.

        Files that can't be fetched any more are left out and named in the notice. The lock is
        never held across a download.
        """
        s = self.session(uid)
        missing = []
        total, mine = len(recipe["items"]), None
        # Reservations in s.pending that still belong to this restore. Once an item is handled its
        # reservation is released; a later upload of the same name by the user is theirs, never ours.
        owned = {it["name"] for it in recipe["items"]}
        try:
            ipa = recipe["ipa"]
            if not await self.download_ipa(uid, job, ipa["file_id"], self.safe_name(ipa["name"]),
                                           ipa["size"], show_home=False):
                return
            for i, it in enumerate(recipe["items"]):
                kind, name = it["kind"], it["name"]
                async with self.lock(uid):  # say on Home which add-on is on its way
                    cur = self.staging_job(uid)
                    if cur is None or cur.id != job.id:
                        return
                    if self.item_over(uid, it):
                        # Over the user's upload limit now (lowered, or a role lost since the
                        # recipe was made): never fetched, named in the notice instead.
                        s.pending.pop((job.id, name), None)
                        owned.discard(name)
                        missing.append(name)
                        continue
                    last = self.noticed.get(job.id)
                    if (s.view == "home" and not (s.awaiting and s.awaiting[0] == job.id)
                            and self.held(cur.spec.get("chat_id")) <= 0
                            and (last is None or last == mine
                                 or time.monotonic() - last >= self.notice_keep)):  # keep others' notices
                        note = ui.notice("again_fetching", n=i + 1, total=total)
                        if await self.show(cur, ui.View("home", notice=note)):
                            mine = self.noticed.get(job.id)
                tmp = job.p("in", f".upload-{secrets.token_hex(6)}")
                error, keys = await self.download_addon(kind, it["file_id"], name, tmp)
                async with self.lock(uid):
                    s.pending.pop((job.id, name), None)
                    owned.discard(name)
                    cur = self.staging_job(uid)
                    if cur is None or cur.id != job.id:
                        self.remove_quietly(tmp)
                        return  # discarded or replaced meanwhile
                    if error is None:
                        error = self.place_addon(cur, kind, tmp, name, name)
                    self.remove_quietly(tmp)
                    if error is None:
                        self.store_addon(cur, s, kind, name, it["file_id"], keys)
                    else:
                        missing.append(name)
            async with self.lock(uid):
                cur = self.staging_job(uid)
                if cur is None or cur.id != job.id:
                    return
                note = ui.notice("again")
                if missing:
                    note = ui.Html(f"{note}\n{ui.notice('again_missing', names=missing)}")
                s.view = "home"
                await self.show(cur, ui.View("home", notice=note), bump=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Patch again failed: %s", type(e).__name__)
            async with self.lock(uid):
                cur = self.staging_job(uid)
                if cur is not None and cur.id == job.id:
                    for name in owned:
                        s.pending.pop((job.id, name), None)
                    owned.clear()
                    await self.show(cur, self.current_view(cur), bump=True)
        finally:
            self.restoring.discard(job.id)
            for name in owned:  # only reservations this restore still holds; the user's own stay
                s.pending.pop((job.id, name), None)
            if missing:
                log.info("Patch again: %d file(s) could not be fetched again", len(missing))

    # ---------- tweak library ----------

    def library_path(self, uid: int) -> str:
        return os.path.join(self.cfg.jobs_dir, LIBRARY, f"{int(uid)}.json")

    def load_library(self, uid) -> list[dict]:
        """The user's saved add-ons, oldest first; entries that don't check out are left out."""
        if not isinstance(uid, int) or isinstance(uid, bool):
            return []
        try:
            with open(self.library_path(uid), encoding="utf-8") as f:
                r = json.loads(f.read(LIBRARY_MAX_BYTES + 1))
        except (OSError, ValueError):
            return []
        if not isinstance(r, dict) or r.get("user_id") != uid or not isinstance(r.get("items"), list):
            return []
        out, ids, names = [], set(), set()
        for it in r["items"]:
            try:
                iid, name, stored, kind = it["id"], it["name"], it["stored_name"], it["kind"]
                size, fid, at = it["size"], it["file_id"], float(it["saved_at"])
            except (KeyError, TypeError, ValueError):
                continue
            ext = os.path.splitext(stored if isinstance(stored, str) else "")[1].lower()
            if (not isinstance(iid, str) or not ui.LIB_ID_RE.fullmatch(iid) or iid in ids
                    or kind not in LIBRARY_KINDS or not self.safe_in_name(stored) or stored in RESERVED
                    or stored in names or len(stored) > 100
                    or ext not in (INJECT_EXTS if kind == "files" else (".cyan",))
                    or not isinstance(name, str) or not name or len(name) > 256
                    or not isinstance(size, int) or isinstance(size, bool) or size < 0
                    or not isinstance(fid, str) or not 0 < len(fid) <= 512 or not math.isfinite(at)):
                continue
            ids.add(iid)
            names.add(stored)
            out.append({"id": iid, "name": name, "stored_name": stored, "kind": kind, "size": size,
                        "file_id": fid, "saved_at": at, "cmd": it.get("cmd")})
            if len(out) >= LIBRARY_MAX:
                break
        # Command names: a stored one is kept when it is valid, not reserved and not taken by an
        # earlier item; the rest (items saved before commands existed) get one derived from their
        # file name, in file order, and the library is written back once (best effort).
        # A stored library command wins over a preset's (load_presets re-derives that one); a new
        # one avoids the presets' commands too.
        used, migrate = set(), []
        for it in out:
            c = it["cmd"]
            if cmds.is_valid(c) and c not in cmds.RESERVED and c not in used:
                used.add(c)
            else:
                migrate.append(it)
        avoid = self.raw_preset_cmds(uid) if migrate else set()
        for it in migrate:
            it["cmd"] = cmds.derive(it["stored_name"], used | avoid)
            used.add(it["cmd"])
        if migrate:
            self.save_library(uid, out)
        return out

    def save_library(self, uid: int, items: list[dict]) -> bool:
        """Written atomically, mode 0600; an empty library removes the file. False on failure."""
        path = self.library_path(uid)
        if not items:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("could not save the tweak library: %s", type(e).__name__)
                return False
            return True
        return self.write_private(path, {"user_id": uid, "items": items[:LIBRARY_MAX]}, "tweak library")

    def save_to_library(self, job: jq.Job, i: int,
                        name: str) -> tuple[Optional[ui.Html], Optional[str]]:
        """Keep add-on i of the job in the user's library. Caller holds the lock.

        Returns (notice, alert): the notice to show, or the alert when it could not be saved (the
        add-on has no usable source file, or the library file could not be written). The same name
        and size is already there (nothing changes); the same name with another size replaces that
        item (one current version of a tweak).
        """
        spec = job.spec
        uid = spec.get("user_id")
        src = spec.get("sources") if isinstance(spec.get("sources"), dict) else {}
        fid = src.get(name)
        kind = "files" if i < len(spec.get("files") or []) else "cyan"
        try:
            size = os.path.getsize(job.p("in", name))
        except OSError:
            size = -1
        if not isinstance(fid, str) or not 0 < len(fid) <= 512 or size < 0 or len(name) > 100:
            log.warning("library save skipped: the add-on has no usable source")
            return None, ui.LIB_NO_SOURCE_ALERT
        items = self.load_library(uid)
        old = next((it for it in items if it["stored_name"] == name), None)
        if old is not None and old["size"] == size:
            return ui.notice("lib_dup", name=name), None
        items = [it for it in items if it is not old]
        if len(items) >= LIBRARY_MAX:
            return ui.notice("lib_full", max_items=LIBRARY_MAX), None
        ids = {it["id"] for it in items}
        # A newer version of a saved tweak keeps its id (presets point at it) and its command (the
        # user may have renamed it).
        iid = old["id"] if old is not None else secrets.token_hex(3)
        while iid in ids:
            iid = secrets.token_hex(3)
        cmd = (old["cmd"] if old is not None else
               cmds.derive(name, [it["cmd"] for it in items] + [p["cmd"] for p in self.load_presets(uid)[0]]))
        items.append({"id": iid, "name": name, "stored_name": name, "kind": kind, "size": size,
                      "file_id": fid, "saved_at": time.time(), "cmd": cmd})
        if not self.save_library(uid, items):
            return None, ui.LIB_SAVE_FAILED_ALERT
        return ui.notice("saved", name=name, replaced=old is not None, cmd=cmd), None

    def library_remove(self, uid: int, iid: str) -> tuple[bool, Optional[ui.Html]]:
        """Forget a library item (its file id only; jobs keep their copies).

        Returns (found, notice): found is False when the id is not in the user's library; the
        notice is None when the library file could not be written (the item is still saved).
        """
        items = self.load_library(uid)
        item = next((it for it in items if it["id"] == iid), None)
        if item is None:
            return False, None
        if not self.save_library(uid, [it for it in items if it is not item]):
            return True, None
        return True, ui.notice("lib_removed", name=item["name"])

    def library_add(self, s: Session, job: jq.Job, iid: str) -> tuple[bool, Optional[ui.Html]]:
        """Start re-fetching a library item into the job. Caller holds the lock.

        Returns (found, notice): found is False when the id is not in the user's library; the
        notice says why the item can't be added (duplicate, over the limit, low disk), or is None
        when the fetch started (it runs as a task; the lock is never held across it).
        """
        item = next((it for it in self.load_library(job.spec.get("user_id")) if it["id"] == iid), None)
        if item is None:
            return False, None
        note = self.library_reserve(s, job, item)
        if note is not None:
            return True, note
        task = asyncio.create_task(self.fetch_library_item(job.spec.get("user_id"), job, item))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True, None

    def library_reserve(self, s: Session, job: jq.Job, item: dict) -> Optional[ui.Html]:
        """Check that a library item can go into the job and reserve its name in s.pending.

        Caller holds the lock. Returns None when reserved (the caller must fetch it or release the
        reservation), else the notice saying why not (duplicate, over the limit, too big, low disk).
        """
        target, kind = item["stored_name"], item["kind"]
        names = list(job.spec.get("files") or []) + list(job.spec.get("cyan") or [])
        pend = [n for (jid, n), k in s.pending.items() if jid == job.id and k in ("files", "cyan")]
        if target in names or target in RESERVED or (job.id, target) in s.pending:
            return ui.notice("dup", name=target)
        uid = job.spec.get("user_id")
        if len(names) + len(pend) >= self.addon_limit(uid):
            return ui.notice("limit", max_files=self.addon_limit(uid))
        note = self.refused_features(uid, access.features_of_kind(kind))
        if note is not None:
            return note
        limit = self.too_big(kind, item["size"], uid)
        if limit is not None:
            return ui.notice("too_big", name=target, size=item["size"], limit=limit)
        if not self.disk_ok():
            return ui.notice("low_disk", free_gb=self.free_gb())
        s.pending[(job.id, target)] = kind
        return None

    async def fetch_library_now(self, uid: int, job: jq.Job,
                                item: dict) -> tuple[str, Optional[ui.Html]]:
        """Re-fetch a reserved library item into the job (the same fetch as an upload) and release
        its reservation. The lock is taken only after the download.

        Returns ('ok', the added notice), ('failed', the error notice) or ('gone', None) when the
        job was discarded or replaced meanwhile. The worker checks the file like any upload.
        """
        s = self.session(uid)
        kind, target = item["kind"], item["stored_name"]
        tmp = job.p("in", f".upload-{secrets.token_hex(6)}")
        try:
            error = None
            try:
                await self.fetch(item["file_id"], tmp)
            except Exception as e:
                log.warning("library add failed: %s", type(e).__name__)
                error = ui.notice("lib_failed", name=target)
            async with self.lock(uid):
                s.pending.pop((job.id, target), None)
                cur = self.staging_job(uid)
                if cur is None or cur.id != job.id:
                    return "gone", None
                if error is None:
                    error = self.place_addon(cur, kind, tmp, target, target)
                if error is not None:
                    return "failed", error
                try:
                    return "ok", self.store_addon(cur, s, kind, target, item["file_id"], None)
                except OSError as e:
                    log.warning("library add failed: %s", type(e).__name__)
                    return "failed", ui.notice("lib_failed", name=target)
        finally:
            self.remove_quietly(tmp)

    async def fetch_library_item(self, uid: int, job: jq.Job, item: dict) -> None:
        """The library button's task: fetch_library_now, then show Home with the result."""
        s = self.session(uid)
        target = item["stored_name"]
        owned = True  # this task's reservation in s.pending; once released, a same-named one is the user's
        try:
            state, note = await self.fetch_library_now(uid, job, item)
            owned = False
            if state == "gone":
                return
            async with self.lock(uid):
                cur = self.staging_job(uid)
                if cur is None or cur.id != job.id:
                    return
                if state == "ok" and not ((s.awaiting and s.awaiting[0] == cur.id) or not cur.spec.get("ipa")):
                    view = ui.View("home", notice=note)
                else:
                    view = self.current_view(cur, note)  # keep a prompt (or Receiving) on screen
                await self.show(cur, view)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("library add failed: %s", type(e).__name__)
        finally:
            if owned:
                s.pending.pop((job.id, target), None)

    # ---------- presets ----------

    def presets_path(self, uid: int) -> str:
        return os.path.join(self.cfg.jobs_dir, PRESETS, f"{int(uid)}.json")

    def read_presets_file(self, uid) -> Optional[dict]:
        """The raw presets file (a dict for this user), or None."""
        if not isinstance(uid, int) or isinstance(uid, bool):
            return None
        try:
            with open(self.presets_path(uid), encoding="utf-8") as f:
                r = json.loads(f.read(PRESETS_MAX_BYTES + 1))
        except (OSError, ValueError):
            return None
        if not isinstance(r, dict) or r.get("user_id") != uid or not isinstance(r.get("presets"), list):
            return None
        return r

    def raw_preset_cmds(self, uid) -> set:
        """The presets' command names as stored (for load_library, which must not call load_presets)."""
        r = self.read_presets_file(uid)
        return {p["cmd"] for p in (r or {}).get("presets", [])
                if isinstance(p, dict) and cmds.is_valid(p.get("cmd"))}

    def load_presets(self, uid) -> tuple[list[dict], Optional[str]]:
        """The user's presets (oldest first) and the default preset's id (or None).

        Entries that don't check out are left out; options are cleaned (per-app values dropped);
        item ids are kept by shape only (apply reports and prunes the ones no longer in the
        library). A command that is invalid, reserved or taken by a library item or an earlier
        preset is derived again from the name, and the file is written back once.
        """
        r = self.read_presets_file(uid)
        if r is None:
            return [], None
        out, ids, seen_bundles = [], set(), set()
        for p in r["presets"]:
            if not isinstance(p, dict):
                continue
            pid, name = p.get("id"), ui.clean_preset_name(p.get("name"))
            if not isinstance(pid, str) or not ui.LIB_ID_RE.fullmatch(pid) or pid in ids or name is None:
                continue
            o = p.get("options")
            o = opt.clean_options(o if isinstance(o, dict) else {})
            items = []
            for i in p.get("items") if isinstance(p.get("items"), list) else []:
                if isinstance(i, str) and ui.LIB_ID_RE.fullmatch(i) and i not in items:
                    items.append(i)
            items = items[:LIBRARY_MAX]
            raw_labels = p.get("labels") if isinstance(p.get("labels"), dict) else {}
            labels = {i: raw_labels[i][:256] for i in items
                      if isinstance(raw_labels.get(i), str) and raw_labels[i]}
            bundles = []
            for b in p.get("bundles") if isinstance(p.get("bundles"), list) else []:
                if (isinstance(b, str) and BUNDLE_RE.fullmatch(b) and b not in seen_bundles
                        and len(bundles) < PRESET_BUNDLES_MAX):
                    bundles.append(b)
                    seen_bundles.add(b)  # one preset per app: the first one wins
            try:
                created = float(p.get("created") or 0)
            except (TypeError, ValueError):
                created = 0.0
            ids.add(pid)
            out.append({"id": pid, "name": name, "cmd": p.get("cmd"),
                        "options": {k: v for k, v in o.items() if k not in APP_KEYS},
                        "touched": self.clean_touched(p.get("touched")), "items": items, "labels": labels,
                        "bundles": bundles, "created": created if math.isfinite(created) else 0.0})
            if len(out) >= PRESETS_MAX:
                break
        used, migrate = {it["cmd"] for it in self.load_library(uid)}, []
        for p in out:
            c = p["cmd"]
            if cmds.is_valid(c) and c not in cmds.RESERVED and c not in used:
                used.add(c)
            else:
                migrate.append(p)
        for p in migrate:
            p["cmd"] = cmds.derive_preset(p["name"], used)
            used.add(p["cmd"])
        default = r.get("default") if r.get("default") in ids else None
        if migrate:
            self.save_presets(uid, out, default)
        return out, default

    def save_presets(self, uid: int, presets: list[dict], default: Optional[str]) -> bool:
        """Written atomically, mode 0600; no presets removes the file. False on failure."""
        path = self.presets_path(uid)
        if not presets:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as e:
                log.warning("could not save the presets: %s", type(e).__name__)
                return False
            return True
        ids = {p["id"] for p in presets}
        data = {"user_id": uid, "default": default if default in ids else None,
                "presets": presets[:PRESETS_MAX]}
        return self.write_private(path, data, "presets")

    def presets_shown(self, uid) -> tuple[list[dict], Optional[str]]:
        """The presets as ui shows them (no file ids exist in a preset) and the default's id."""
        presets, default = self.load_presets(uid)
        return ([{k: p[k] for k in ("id", "name", "cmd", "options", "items", "bundles")} for p in presets],
                default)

    def find_preset(self, uid, pid: str) -> tuple[list[dict], Optional[str], Optional[dict]]:
        presets, default = self.load_presets(uid)
        return presets, default, next((p for p in presets if p["id"] == pid), None)

    async def preset_verb(self, s: Session, job: jq.Job, verb: str,
                          pid: str) -> tuple[Optional[str], bool]:
        """The presets view's buttons: pa apply, pd default on/off, px delete, pr rename its
        command. Caller holds the lock."""
        uid = job.spec.get("user_id")
        s.awaiting, s.renaming = None, None
        presets, default, p = self.find_preset(uid, pid)
        if p is None:
            await self.show(job, ui.View("presets"))
            return ui.PRESET_STALE_ALERT, True
        if verb == "pa":
            codes = self.preset_features(p, self.load_library(uid))
            refused = self.refused_features(uid, codes)
            if refused is not None:
                await self.show(job, ui.View("presets", notice=refused))
                return self.refused_alert(uid, codes), True
            note = self.apply_preset(s, job, presets, default, p, None)
            s.view = "home"
            await self.show(job, self.current_view(job, note))  # Home (or Receiving)
        elif verb == "pr":
            s.awaiting, s.renaming = (job.id, PRESET_RENAME), pid
            await self.show(job, ui.View("preset_rename", prompt_key=pid))
        else:
            if verb == "pd":
                on = default != pid
                note = ui.notice("preset_default", name=p["name"], on=on)
                default = pid if on else None
            else:  # px: no confirm (jobs keep their options; the library keeps its items)
                presets = [x for x in presets if x is not p]
                default = None if default == pid else default
                note = ui.notice("preset_deleted", name=p["name"])
            if not self.save_presets(uid, presets, default):
                await self.show(job, ui.View("presets"))
                return ui.LIB_UPDATE_FAILED_ALERT, True
            await self.show(job, ui.View("presets", notice=note))
        return None, False

    async def save_preset(self, s: Session, job: jq.Job, text: str) -> str:
        """The preset name prompt's answer: save the job's options and its add-ons that are in the
        library as a preset (the same name replaces that preset) and remember the app's bundle id.

        Caller holds the lock. Returns the reaction for the user's message.
        """
        spec = job.spec
        uid = spec.get("user_id")
        name = ui.clean_preset_name(text)
        if name is None:
            await self.show(job, ui.View("preset_name", error=ui.notice("preset_bad_name", input=text)))
            return "👎"
        presets, default = self.load_presets(uid)
        library = self.load_library(uid)
        o = {k: v for k, v in opt.clean_options(spec.get("options") or {}).items() if k not in APP_KEYS}
        items, labels, not_saved = [], {}, []
        for n in list(spec.get("files") or []) + list(spec.get("cyan") or []):
            try:
                size = os.path.getsize(job.p("in", n)) if self.safe_in_name(n) else -1
            except OSError:
                size = -1
            hit = next((it for it in library if it["stored_name"] == n and it["size"] == size), None)
            if hit is None:
                not_saved.append(n)
            elif hit["id"] not in items:
                items.append(hit["id"])
                labels[hit["id"]] = hit["name"]
        s.awaiting = None
        if not o and not items:
            await self.show(job, ui.View("opts", notice=ui.notice("preset_empty")))
            return "👎"
        old = next((p for p in presets if p["name"].casefold() == name.casefold()), None)
        if old is None and len(presets) >= PRESETS_MAX:
            await self.show(job, ui.View("presets", notice=ui.notice("preset_full", max_items=PRESETS_MAX)))
            return "👎"
        info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
        bundle = info.get("bundle_id")
        bundle = bundle if isinstance(bundle, str) and BUNDLE_RE.fullmatch(bundle) else None
        if old is None:
            ids = {p["id"] for p in presets}
            pid = secrets.token_hex(3)
            while pid in ids:
                pid = secrets.token_hex(3)
            taken = [it["cmd"] for it in library] + [p["cmd"] for p in presets]
            entry = {"id": pid, "cmd": cmds.derive_preset(name, taken), "bundles": [], "created": time.time()}
            presets.append(entry)
        else:
            entry = old
        entry.update(name=name, options=o, touched=self.clean_touched(spec.get("touched")), items=items,
                     labels=labels)
        if bundle is not None:  # one preset per app: this one now
            for p in presets:
                p["bundles"] = [b for b in p["bundles"] if b != bundle]
            entry["bundles"] = ([bundle] + entry["bundles"])[:PRESET_BUNDLES_MAX]
        if not self.save_presets(uid, presets, default):
            await self.show(job, ui.View("opts"))
            await self.quietly(self.bot.send_message(spec.get("chat_id"), ui.LIB_UPDATE_FAILED_ALERT))
            return "👎"
        s.view = "presets"
        await self.show(job, ui.View("presets", notice=ui.notice(
            "preset_saved", name=name, cmd=entry["cmd"], replaced=old is not None, bundle=bundle,
            not_saved=not_saved)))
        return "👌"

    async def rename_preset(self, s: Session, job: jq.Job, pid: str, text: str) -> str:
        """The preset rename prompt's answer: a new command name for preset pid (the library rename's
        rules; library and preset commands share one namespace). Caller holds the lock."""
        uid = job.spec.get("user_id")
        presets, default, p = self.find_preset(uid, pid)
        if p is None:
            s.awaiting, s.renaming = None, None
            await self.show(job, ui.View("presets"))
            return "👎"
        taken = [it["cmd"] for it in self.load_library(uid)] + [x["cmd"] for x in presets if x is not p]
        new, problem = cmds.check_rename(text, taken)
        if new is None:
            err = ui.notice(f"cmd_{problem}", input=text)  # cmd_bad, cmd_reserved or cmd_taken
            await self.show(job, ui.View("preset_rename", prompt_key=pid, error=err))
            return "👎"
        if new != p["cmd"]:
            p["cmd"] = new
            if not self.save_presets(uid, presets, default):
                await self.show(job, ui.View("preset_rename", prompt_key=pid))
                await self.quietly(self.bot.send_message(job.spec.get("chat_id"), ui.LIB_UPDATE_FAILED_ALERT))
                return "👎"
        s.awaiting, s.renaming = None, None
        await self.show(job, ui.View("presets", notice=ui.notice("preset_renamed", cmd=new, name=p["name"])))
        return "👌"

    @staticmethod
    def preset_features(p: dict, library: list[dict]) -> set:
        """The features applying preset p needs: presets, its options, and its library items."""
        spec: dict = {"options": p.get("options") or {}, "touched": p.get("touched") or []}
        by_id = {it["id"]: it for it in library}
        for i in p.get("items") or []:
            it = by_id.get(i)
            if it is not None:
                spec.setdefault(it["kind"], []).append(it["stored_name"])
        used = access.features_used(spec) | {"presets"}
        if spec.get("files") or spec.get("cyan"):
            used.add("library")
        return used

    def preset_items(self, uid, presets: list[dict], default: Optional[str], p: dict,
                     library: list[dict]) -> tuple[list[dict], list[str]]:
        """(the preset's library items, names of the ones no longer in the library). The missing ids
        are dropped from the preset (written back, best effort)."""
        by_id = {it["id"]: it for it in library}
        found = [by_id[i] for i in p["items"] if i in by_id]
        gone = [i for i in p["items"] if i not in by_id]
        names = [p["labels"].get(i) or "a saved tweak" for i in gone]
        if gone:
            p["items"] = [i for i in p["items"] if i in by_id]
            p["labels"] = {i: n for i, n in p["labels"].items() if i in by_id}
            self.save_presets(uid, presets, default)
        return found, names

    def apply_preset(self, s: Session, job: jq.Job, presets: list[dict], default: Optional[str],
                     p: dict, why: Optional[str], keep_job: bool = False) -> ui.Html:
        """Set the job's options to the preset's (its per-app values stay) and start fetching its
        library items (one task, the same fetch as a library add). Caller holds the lock.

        keep_job (auto-apply): the job's own options and touched keys win over the preset's. A job
        with a tweak keeps Thin on unless the preset (or the user) set Thin by hand.

        Returns the 'Applied' notice; the fetch task shows it again, with anything that could not be
        added, once its items are in.
        """
        spec = job.spec
        uid = spec.get("user_id")
        cur = opt.clean_options(spec.get("options") or {})
        touched = self.clean_touched(p["touched"])  # the preset's own choices (Thin included)
        o = dict(p["options"])
        if keep_job:
            # Auto-apply: what the user set by hand while the .ipa was arriving stays on top of the
            # preset; a value the job only got by default (Thin, turned on by an added tweak)
            # gives way to the preset's own choice for that key.
            job_touched = self.clean_touched(spec.get("touched"))
            for k, v in cur.items():
                if k in touched and k not in job_touched:
                    continue
                o[k] = v
            for k in job_touched:
                if k not in cur:
                    o.pop(k, None)  # turned off by hand
            touched += [k for k in job_touched if k not in touched]
        else:
            o.update({k: cur[k] for k in APP_KEYS if k in cur})
            if not spec.get("ipa"):
                spec["own_setup"] = True  # set up by hand while receiving: no auto-apply on arrival
        has_tweak = bool(spec.get("files")) or any(
            jid == job.id and k == "files" for (jid, _), k in s.pending.items())
        if has_tweak and "thin" not in touched:
            o["thin"] = True  # Thin by default with tweaks, as when the tweak was added
        spec["options"] = opt.clean_options(o)
        spec["touched"] = touched
        job.save_spec()
        found, missing = self.preset_items(uid, presets, default, p, self.load_library(uid))
        in_job = set(spec.get("files") or []) | set(spec.get("cyan") or [])
        reserved = []
        for item in found:
            if item["stored_name"] in in_job or (job.id, item["stored_name"]) in s.pending:
                continue  # already there, or on its way
            if self.library_reserve(s, job, item) is not None:
                missing.append(item["name"])  # over the limit, too big or low disk
            else:
                reserved.append(item)
        if reserved:
            task = asyncio.create_task(self.fetch_preset_items(uid, job, reserved, p["name"], why, missing))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        return ui.notice("preset_applied", name=p["name"], why=why, missing=missing)

    def auto_preset(self, s: Session, job: jq.Job) -> Optional[ui.Html]:
        """A new .ipa panel: apply the preset remembered for the app's bundle id, else the default
        preset. Returns the notice, or None when there is none. Caller holds the lock.

        Skipped when the user already set the job up while its .ipa was arriving (a command message
        or a preset applied by hand: spec["own_setup"]); that setup is theirs, as for a reply command.
        """
        if job.spec.get("own_setup"):
            return None
        uid = job.spec.get("user_id")
        if not self.store.feature_ok(uid, "presets"):
            return None
        presets, default = self.load_presets(uid)
        if not presets:
            return None
        info = job.spec.get("info") if isinstance(job.spec.get("info"), dict) else {}
        bundle = info.get("bundle_id")
        p = next((x for x in presets if bundle and bundle in x["bundles"]), None)
        why = "bundle"
        if p is None:
            p = next((x for x in presets if x["id"] == default), None)
            why = "default"
        if p is None:
            return None
        refused = self.refused_features(uid, self.preset_features(p, self.load_library(uid)))
        if refused is not None:
            return refused  # not applied: the panel says what it would need
        return self.apply_preset(s, job, presets, default, p, why, keep_job=True)

    async def fetch_preset_items(self, uid: int, job: jq.Job, items: list[dict], name: str,
                                 why: Optional[str], missing: list[str]) -> None:
        """Fetch a preset's reserved library items one by one, then show Home with the 'Applied'
        notice (and what could not be added). The lock is never held across a download."""
        s = self.session(uid)
        owned = {it["stored_name"] for it in items}
        missing = list(missing)
        try:
            for item in items:
                state, _ = await self.fetch_library_now(uid, job, item)
                owned.discard(item["stored_name"])
                if state == "gone":
                    return
                if state != "ok":
                    missing.append(item["name"])
            async with self.lock(uid):
                cur = self.staging_job(uid)
                if cur is None or cur.id != job.id:
                    return
                note = ui.notice("preset_applied", name=name, why=why, missing=missing)
                if (s.awaiting and s.awaiting[0] == cur.id) or not cur.spec.get("ipa"):
                    view = self.current_view(cur, note)  # keep a prompt (or Receiving) on screen
                else:
                    view = ui.View("home", notice=note)
                await self.show(cur, view)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("preset add failed: %s", type(e).__name__)
        finally:
            for target in owned:  # reservations not handled: release them
                s.pending.pop((job.id, target), None)

    # ---------- job tracking ----------

    def track(self, job_id: str) -> None:
        if job_id in self.tracked:
            return
        self.tracked.add(job_id)
        task = asyncio.create_task(self._track(job_id))

        def done(_t: asyncio.Task) -> None:
            self.tracked.discard(job_id)
            self.shown.pop(job_id, None)
            self.edited.pop(job_id, None)
            self.noticed.pop(job_id, None)
            self.confirming.discard(job_id)
            self.gprogress.pop(job_id, None)
            if _t.cancelled():
                return
            if _t.exception() is not None:
                log.error("tracker for %s failed: %r", job_id, _t.exception())

        task.add_done_callback(done)

    async def _track(self, job_id: str) -> None:
        give_up = time.time() + self.cfg.job_ttl + self.cfg.job_timeout + 600
        final_deadline = None  # a final view that could not be shown is retried until then
        while time.time() < give_up:
            job = jq.load(self.cfg.jobs_dir, job_id)
            if job is None:
                return
            uid = job.spec.get("user_id")
            if job.state == jq.STAGING:
                return
            if job.state == jq.DONE:
                await self.deliver(job)
                return
            async with self.lock(uid):
                job = jq.load(self.cfg.jobs_dir, job_id)
                if job is None:
                    return
                state = job.state
                final = None
                if state == jq.CANCELLED or (state == jq.QUEUED and job.cancel_requested()):
                    final = "cancelled"
                elif state == jq.FAILED:
                    final = "failed"
                held = self.held(job.spec.get("chat_id")) > 0  # flood wait: skip this poll
                if final is not None:
                    if final_deadline is None:
                        final_deadline = time.time() + max(60, self.cfg.job_ttl)
                    shown = not held and await self.show(job, ui.View(final))
                    if shown or time.time() >= final_deadline:
                        self.record(job, final)
                        job.delete()
                        self.forget_panel(job_id)
                        return
                elif state in jq.ACTIVE_STATES and job_id not in self.confirming and not held:
                    await self.progress(job)
            await asyncio.sleep(self.poll)

    async def progress(self, job: jq.Job) -> None:
        """Queued/running view; a change of view edits at once, a ticking clock at most every min_edit s.
        In a group every progress edit waits group_progress s and a free slot (coalesced)."""
        if not self.progress_due(job):
            return
        view = self.progress_view(job)
        try:
            text, kb = ui.render(view, self.ctx(job))
        except Exception:
            log.exception("render failed")
            return
        now = time.time()
        last = self.shown.get(job.id)
        if last is not None and (last.text == text or
                                 (last.view == view.name and
                                  (now - last.at < self.min_edit or
                                   time.monotonic() - self.edited.get(job.id, -math.inf) < self.min_edit))):
            return
        if await self.put(job, text, kb):
            self.shown[job.id] = Shown(view.name, text, now)
            self.progress_sent(job)

    def record(self, job: jq.Job, state: str) -> None:
        """Count a finished job in the stats, once (the tracker retries; a restart re-tracks)."""
        marker = job.p(".counted")
        if job.id in self.recorded or os.path.exists(marker):
            return  # after a restart the marker says it was counted already
        self.recorded.add(job.id)
        try:
            with open(marker, "w"):
                pass
        except OSError:
            pass
        if len(self.recorded) > 10000:
            self.recorded.clear()
            self.recorded.add(job.id)
        uid = job.spec.get("user_id")
        reason = job.status.get("reason") if isinstance(job.status, dict) else None
        if state == "cancelled":
            reason = "cancelled"
        try:
            self.store.record_job(uid if isinstance(uid, int) else 0, state,
                                  reason if isinstance(reason, str) else None)
        except Exception as e:
            log.error("could not record stats: %s", type(e).__name__)

    @staticmethod
    def wire_name(spec: dict) -> str:
        """The result's file name as sent in the multipart header.

        aiohttp writes it raw (UTF-8) inside filename="...", the browser form (RFC 7578), and
        refuses control characters with a ValueError. ui.out_name never yields those, but if a
        name ever carries one, or a quote, backslash or slash, fall back to an ASCII name from the
        bundle ID so the upload itself cannot fail on the name.
        """
        name = ui.out_name(spec)
        if not any(ord(ch) < 32 or ord(ch) == 127 or ch in '"\\/' for ch in name):
            return name
        info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
        stem = SAFE_NAME.sub("_", str(info.get("bundle_id") or "").rsplit(".", 1)[-1]).strip("._")
        return (stem[:80] or "app") + "-patched.ipa"

    async def chat_action(self, chat_id) -> None:
        while True:
            await self.quietly(self.bot.send_chat_action(chat_id, "upload_document"))
            await asyncio.sleep(4)

    async def upload_ticker(self, job: jq.Job, uid, chat) -> None:
        """Re-render 'uploading' every up_tick s while send_document runs. Cosmetic: never raises.

        Edits only the existing panel (never posts a new one), takes the lock only around the
        edit, skips flood waits and edits only when the text changed.
        """
        try:
            last = ui.render(ui.View("uploading"), self.ctx(job))[0]  # what deliver() just showed
            while True:
                await asyncio.sleep(self.up_tick)
                if self.held(chat) > 0:
                    continue
                async with self.lock(uid):
                    mid = self.panel_id(job)
                    if mid is None or not self.progress_due(job):
                        continue
                    text, kb = ui.render(ui.View("uploading"), self.ctx(job))
                    if text != last and await self.edit_panel(chat, mid, text, kb) == "ok":
                        last = text
                        self.edited[job.id] = time.monotonic()
                        self.progress_sent(job)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("upload ticker stopped: %s", type(e).__name__)

    @staticmethod
    def thumbnail(job: jq.Job) -> Optional[str]:
        """The worker's out/thumb.jpg (the app's icon) when it is a regular file Telegram takes
        (a JPEG up to 200 KB); else None and the document goes without a thumbnail."""
        path = job.p("out", "thumb.jpg")
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= THUMB_MAX_BYTES:
                return None
            with open(path, "rb") as f:
                return path if f.read(3) == b"\xff\xd8\xff" else None
        except OSError:
            return None

    async def deliver(self, job: jq.Job) -> None:
        """Send the patched .ipa, then show Done on the panel.

        Private chat: below the panel. A group job: to its owner's private chat when the group
        delivers privately (if they never started the bot, Forbidden: in the group instead, with
        a note), else in the group as a reply to their .ipa, in its topic."""
        uid, chat = job.spec.get("user_id"), job.spec.get("chat_id")
        group = access.is_group_chat(chat)
        async with self.lock(uid):
            to_private = group and self.delivers_private(job)
            ctx = self.ctx(job)
            self.upload_started[job.id] = time.time()
            await self.show(job, ui.View("uploading"))
            cap = ui.caption(ctx)
            name = self.wire_name(job.spec)
            panel = self.panel_id(job)
        # No 'sending a file' status into a group: it would spend the group's few calls a minute.
        action = asyncio.create_task(self.chat_action(uid if to_private else chat)) \
            if not group or to_private else None
        ticker = asyncio.create_task(self.upload_ticker(job, uid, chat))
        sent = False
        out = job.p("out", "patched.ipa")
        try:
            mb = os.path.getsize(out) // MB
        except OSError:
            mb = 0
        t0 = time.monotonic()
        try:
            thumb = self.thumbnail(job)

            async def send(to, caption, reply, thread=None):
                await self.bot.send_document(to, FSInputFile(out, filename=name),
                                             thumbnail=FSInputFile(thumb, filename="thumb.jpg") if thumb else None,
                                             caption=caption, reply_parameters=reply, message_thread_id=thread,
                                             request_timeout=1800)

            if not group:
                await send(chat, cap, ReplyParameters(message_id=panel, allow_sending_without_reply=True)
                           if panel is not None else None)
            else:
                where = "group"
                if to_private:
                    try:
                        await send(uid, cap, None)
                        where = "private"
                    except TelegramForbiddenError:
                        log.info("job %s: private delivery refused, sending it in the group", job.id)
                        note = ui.PRIVATE_FAILED_HTML
                        cap = f"{note}\n{cap}" if ui.ulen(note) + 1 + ui.ulen(cap) <= ui.MAX_CAPTION else cap
                if where == "group":
                    await send(chat, cap, self.group_reply(job), self.thread_of(job))
                job.spec["delivered"] = where  # the Done view says where it went
            sent = True
        except Exception as e:
            log.warning("upload failed: %s", type(e).__name__)
        finally:
            if action is not None:
                action.cancel()
            await self.stop(ticker)
            self.upload_started.pop(job.id, None)
        log.info("job %s: upload mb=%d up=%.1f ok=%s", job.id, mb, time.monotonic() - t0, sent)
        # Show the result on the panel. A failed edit is retried a few times; every wait happens
        # with the user lock released. As a last resort the result goes out as a plain message.
        # Either way it keeps the Patch again button: this job's recipe is the user's latest
        # (never in a group: Patch again is private-only).
        again = ui.again_kb(ui.tag_of(job.id), self.features_of(uid, chat), group)
        self.record(job, jq.DONE)
        for _ in range(self.final_tries):
            wait = self.held(chat)
            if wait > 0:
                await asyncio.sleep(min(wait, 60.0))
            async with self.lock(uid):
                if sent:
                    shown = await self.show(job, ui.View("done"))
                else:
                    shown = await self.put(job, ui.UPLOAD_FAILED, again)
                if shown:
                    job.delete()
                    self.forget_panel(job.id)
                    return
            await asyncio.sleep(self.poll)
        async with self.lock(uid):
            # posted after the document; the checks go with it (the caption points at them)
            text = ui.UPLOAD_FAILED
            if sent:
                try:
                    text = ui.done_above(self.ctx(job))
                except Exception as e:
                    log.warning("render failed: %s", type(e).__name__)
                    text = ui.DONE_ABOVE
            await self.quietly(self.bot.send_message(chat, text, reply_markup=again,
                                                     message_thread_id=self.thread_of(job) if group else None))
            job.delete()
            self.forget_panel(job.id)

    # ---------- background ----------

    async def janitor_loop(self) -> None:
        while True:
            try:
                n1 = await asyncio.to_thread(janitor.sweep_jobs, self.cfg.jobs_dir,
                                             self.cfg.job_ttl, self.cfg.job_timeout,
                                             keep=frozenset(self.tracked))
                n2 = await asyncio.to_thread(janitor.sweep_bot_api_cache, self.cfg.bot_api_dir,
                                             self.cfg.job_ttl)
                n3 = await asyncio.to_thread(janitor.sweep_recipes, self.cfg.jobs_dir)
                # keep_user_files reads the store's dicts only (no I/O, no await): run it here, not
                # in a thread, so it never sees them half-changed.
                n4 = janitor.sweep_user_files(self.cfg.jobs_dir, self.store.keep_user_files)
                if n1 or n2 or n3 or n4:
                    log.info("janitor removed %d job folder(s), %d cached file(s), %d recipe(s), "
                             "%d old user file(s)", n1, n2, n3, n4)
            except Exception:
                log.exception("janitor failed")
            try:
                self.store.flush()  # last-seen times saved at most once a minute
            except Exception as e:
                log.error("could not save the user registry: %s", type(e).__name__)
            await asyncio.sleep(300)

    async def set_commands(self) -> None:
        """Command menu for the owners and staff (with /admin); the default scope stays empty for
        strangers (a user with a role gets the menu when the role is given: set_menu)."""
        staff = sorted(set(self.cfg.allowed_user_ids) | {u for u, _ in self.store.users_by("staff")})
        for uid in staff:
            await self.set_menu(uid)

    async def set_menu(self, uid: int) -> None:
        """uid's own command menu for their current role (none for guests)."""
        role = self.store.role_of(uid)
        items = list(COMMANDS) + (list(STAFF_COMMANDS) if access.is_staff_role(role) else [])
        try:
            if role == access.GUEST:
                await self.bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=uid))
            else:
                await self.bot.set_my_commands([BotCommand(command=c, description=d) for c, d in items],
                                               scope=BotCommandScopeChat(chat_id=uid))
        except Exception as e:  # e.g. the user never started the bot
            log.info("command menu not set for one user: %s", type(e).__name__)

    async def run(self) -> None:
        os.makedirs(self.cfg.jobs_dir, exist_ok=True)
        for job in jq.all_jobs(self.cfg.jobs_dir):
            if job.state == jq.STAGING:
                job.delete()  # sessions do not survive a restart
            elif job.state in (jq.QUEUED, jq.RUNNING, jq.DONE, jq.FAILED, jq.CANCELLED):
                self.track(job.id)
        asyncio.create_task(self.janitor_loop())
        await self.set_commands()
        await self.bot.delete_webhook(drop_pending_updates=False)
        try:
            # my_chat_member: added to / removed from groups (ignored while groups are off)
            await self.dp.start_polling(self.bot, allowed_updates=["message", "callback_query", "my_chat_member"])
        finally:
            self.store.flush()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stdout)
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    cfg = Config.from_env()
    log.info("starting; %d owner(s)", len(cfg.allowed_user_ids))
    asyncio.run(App(cfg).run())


if __name__ == "__main__":
    main()
