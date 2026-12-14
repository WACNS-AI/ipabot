"""The control panel (/admin), the access gate's buttons, channel membership and broadcasts.

bot/main.py owns the middleware and the job paths; this module owns everything staff do from
the panel and what refused people can tap (I agree, Ask for access, I joined). Texts and keyboards
come from bot/admin_ui.py; every decision comes from bot/access.Store.

Rules kept here:
  * every panel press re-reads the presser's CURRENT role and permission (a demoted admin's old
    buttons are refused), and the Store checks the hierarchy again on every change;
  * a panel prompt takes the staff member's next message (/cancel drops it, it expires after
    PROMPT_TTL) and is dropped as soon as its permission is gone;
  * channel membership is cached per user (MEMBER_YES_TTL / MEMBER_NO_TTL); an error is "no";
  * a broadcast is plain text (parse_mode None), one at a time, about 20 messages a second,
    honours flood waits, marks users who blocked the bot and can be stopped;
  * logs carry user ids, counts and exception types only: never names, texts or chat titles.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
import traceback
from typing import TYPE_CHECKING, Any, Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, CallbackQuery, InlineKeyboardMarkup, Message

from bot import access, admin_ui, ui
from common import commands as cmds
from common import jobqueue as jq

if TYPE_CHECKING:  # pragma: no cover
    from bot.main import App

log = logging.getLogger("bot.admin")


def log_failure(what: str, e: BaseException) -> None:
    """An unexpected error: its type and where it was raised, never its message (a validation
    error can echo a name, a channel title or a broadcast text)."""
    tb = traceback.extract_tb(e.__traceback__)
    where = f"{os.path.basename(tb[-1].filename)}:{tb[-1].lineno}" if tb else "?"
    log.error("%s: %s at %s", what, type(e).__name__, where)

PREFIX = admin_ui.PREFIX + ":"
PROMPT_TTL = 600            # an open panel prompt expires after this long (s)
MEMBER_YES_TTL = 600        # a membership "yes" is trusted this long (s)
MEMBER_NO_TTL = 60          # a "no" (or an error) this long
JOIN_RECHECK = 5            # "I joined" re-checks at most this often per user (s)
CACHE_MAX = 20000           # per-user dicts are cleared past this size
REQUEST_NOTICES_MAX = 200   # request messages remembered (to mark them answered)
BROADCAST_RATE = 0.05       # seconds between two broadcast messages (~20/s)
BROADCAST_PROGRESS = 5.0    # the panel shows broadcast progress this often (s)
BROADCAST_RETRIES = 3       # flood waits honoured per recipient
GB = 1024 ** 3

# Which permission each prompt needs (re-checked when the answer arrives).
PROMPT_PERMS = {"ch": "settings", "uf": "users", "ua": "users", "mt": "settings", "bc": "broadcast",
                "tw": "settings"}
FORWARD_PROMPTS = ("ch", "ua")   # prompts answered by a forward (a channel post, a user's message)
PROMPT_CLOSED = "The prompt was closed: you sent something else."
PROMPT_OF_VERB = {"ca": "ch", "uf": "uf", "ua": "ua", "mp": "mt", "bp": "bc", "tp": "tw"}
WHY = {
    "self": "You can't change your own role or ban yourself.",
    "owner": "Owners are set in the server config and can't be changed here.",
    "perm": admin_ui.NO_ACCESS_ALERT,
    "rank": "They are at your level or above.",
    "banned": "Unban them first.",
    "same": "Nothing to change.",
    "none": "That request is no longer waiting.",
    "io": "Couldn't save the change. Check the disk.",
    "full": "That's the maximum.",
    "bad": "That doesn't look right.",
    "bad_role": "That doesn't look right.",
    "bad_path": "That doesn't look right.",
}
MEMBER_STATUSES = ("creator", "administrator", "member")


def _status(cm) -> str:
    st = getattr(cm, "status", "")
    return str(getattr(st, "value", st) or "")


def member_status(cm) -> str:
    """A ChatMember's status as a plain string ('' when unknown)."""
    return _status(cm)


def is_member_status(cm) -> bool:
    """A getChatMember result that counts as a member: creator, administrator, member, or
    restricted while still in the chat."""
    st = _status(cm)
    if st in MEMBER_STATUSES:
        return True
    return st == "restricted" and getattr(cm, "is_member", False) is True


class Admin:
    def __init__(self, app: "App"):
        self.app = app
        self.store: access.Store = app.store
        self.panels: dict[int, int] = {}             # staff id -> their panel message id
        self.views: dict[int, dict] = {}             # staff id -> {view, tab, page, target}
        self.prompts: dict[int, tuple[str, float]] = {}  # staff id -> (prompt code, expires at)
        self.member_cache: dict[int, tuple[bool, float]] = {}  # user id -> (member, valid until)
        self.joined_at: dict[int, float] = {}        # user id -> last forced re-check
        self.channel_status: dict[int, str] = {}     # channel id -> ok / not_admin / error
        self.drafts: dict[int, dict] = {}            # staff id -> {text, audience}
        self.bcast: Optional[dict] = None            # the running (or last) broadcast
        self.bcast_task: Optional[asyncio.Task] = None
        self.req_msgs: dict[int, list[tuple[int, int]]] = {}  # requester -> [(chat, message id)]
        self.rate = BROADCAST_RATE
        self.progress_every = BROADCAST_PROGRESS
        self.alerted: set[int] = set()               # ex-staff already told "no longer have access"
        self.roles_seen: Optional[tuple[set, set]] = None  # see _role_history
        self.group_msgs: dict[int, list[tuple[int, int]]] = {}  # group id -> 'You added me' messages

    # ------------------------------------------------------------ routing helpers

    @staticmethod
    def is_admin_update(m: Optional[Message], q: Optional[CallbackQuery]) -> bool:
        """/admin or a panel button (the middleware lets these through for staff only)."""
        if q is not None:
            return isinstance(q.data, str) and q.data.startswith(PREFIX)
        if m is not None and isinstance(m.text, str):
            first = m.text.strip().split(maxsplit=1)[0].lower() if m.text.strip() else ""
            return first.split("@")[0] == "/admin"
        return False

    async def revoke(self, uid: int, q: Optional[CallbackQuery]) -> None:
        """uid is no longer staff (or banned): an open prompt goes, and the first press on a panel
        they had (this run, or a staff role in the audit log: after a restart) gets an alert and
        loses its buttons; later presses get an empty answer (none while banned). Nothing at all
        for anyone who was never staff."""
        self.prompts.pop(uid, None)
        mid = self.panels.pop(uid, None)
        if q is None or not isinstance(q.data, str) or not q.data.startswith(PREFIX):
            return
        if mid is None and not self.was_staff(uid):
            return  # never staff: a crafted press gets nothing
        if uid in self.alerted:
            if not self.store.is_banned(uid):
                await self.app.quietly(q.answer())  # no spinner, no second alert
            return
        if len(self.alerted) > CACHE_MAX:
            self.alerted.clear()
        self.alerted.add(uid)
        msg = q.message
        if isinstance(msg, Message) and msg.chat.id == uid:
            await self.app.quietly(self.app.bot.edit_message_reply_markup(
                chat_id=uid, message_id=msg.message_id, reply_markup=None))
        await self.app.quietly(q.answer(admin_ui.NO_ACCESS_ALERT, show_alert=True))

    def _role_history(self) -> tuple[set, set]:
        """(ids that ever had a stored role, ids that ever were admin or manager), from the audit
        log once, then kept current by note_role."""
        if self.roles_seen is None:
            had, staff = set(), set()
            try:
                for rec in self.store.read_audit(2000):
                    t = rec.get("target")
                    if not isinstance(t, int):
                        continue
                    if rec.get("act") == "approve" or (rec.get("act") == "role"
                                                       and rec.get("detail") in access.STORED_ROLES):
                        had.add(t)
                        if rec.get("detail") in (access.ADMIN, access.MANAGER):
                            staff.add(t)
            except Exception as e:
                log_failure("audit read failed", e)
            self.roles_seen = (had, staff)
        return self.roles_seen

    def note_role(self, target: int, role: Optional[str]) -> None:
        """A role was just given (or a request approved): remember it for was_staff/had_role."""
        had, staff = self._role_history()
        if role in access.STORED_ROLES:
            had.add(target)
            if role in (access.ADMIN, access.MANAGER):
                staff.add(target)
        if self.store.is_staff(target):
            self.alerted.discard(target)  # a new role: a later loss alerts again

    def was_staff(self, uid: int) -> bool:
        """uid is staff now or was admin/manager since start or in the audit log."""
        return self.store.is_staff(uid) or uid in self._role_history()[1]

    def had_role(self, uid: int) -> bool:
        return uid in self._role_history()[0]

    @staticmethod
    def is_access_cb(q: CallbackQuery) -> bool:
        return admin_ui.parse_gate(getattr(q, "data", None)) is not None

    def deny_message(self, uid: int, decision: str) -> tuple[str, Optional[InlineKeyboardMarkup]]:
        return admin_ui.denial(decision, self.store.settings)

    def deny_alert(self, uid: int, decision: str) -> str:
        return admin_ui.denial_alert(decision, self.store.settings)

    def perms(self, uid: int) -> frozenset:
        return frozenset(p for p in access.PERMS if self.store.perm(uid, p))

    # ------------------------------------------------------------ membership

    async def is_member(self, uid: int, force: bool = False) -> Optional[bool]:
        """Is uid a member of the channels (any one or all, per the settings)? Cached; an error or
        a 'left'/'kicked' status is 'no'. None when there are no channels."""
        chans = self.store.channels()
        if not chans:
            return None
        now = time.monotonic()
        hit = self.member_cache.get(uid)
        if hit is not None and not force and hit[1] > now:
            return hit[0]
        results = []
        for c in chans:
            try:
                cm = await self.app.bot.get_chat_member(c["id"], uid)
                results.append(is_member_status(cm))
            except Exception as e:
                log.info("membership check failed: %s", type(e).__name__)
                results.append(False)
        rule = self.store.settings["access"]["membership_rule"]
        member = all(results) if rule == "all" else any(results)
        if len(self.member_cache) > CACHE_MAX:
            self.member_cache.clear()
        self.member_cache[uid] = (member, now + (MEMBER_YES_TTL if member else MEMBER_NO_TTL))
        return member

    async def check_channels(self) -> None:
        """Is the bot an admin in each channel? (shown on Channels and as a Home warning)"""
        status = {}
        for c in self.store.channels():
            try:
                cm = await self.app.bot.get_chat_member(c["id"], self.app.bot.id)
                status[c["id"]] = "ok" if _status(cm) in ("creator", "administrator") else "not_admin"
            except Exception as e:
                log.info("channel check failed: %s", type(e).__name__)
                status[c["id"]] = "error"
        self.channel_status = status

    # ------------------------------------------------------------ the gate's buttons

    async def on_access_button(self, q: CallbackQuery, decision: Optional[str] = None) -> None:
        """✅ I agree, 🙋 Ask for access, ✅ I joined. decision: the middleware's (None: ok)."""
        uid = q.from_user.id
        verb = admin_ui.parse_gate(q.data)
        decision = decision or access.OK
        answer = None
        try:
            if verb == "ok":
                answer = await self._agree(q, uid, decision)
            elif verb == "rq":
                answer = await self._request(q, uid, decision)
            elif verb == "jn":
                answer = await self._joined(q, uid, decision)
        except Exception as e:
            log_failure("gate button failed", e)
        await self.app.quietly(q.answer(answer or None, show_alert=bool(answer)))

    async def _drop_keyboard(self, q: CallbackQuery, text: Optional[str] = None) -> None:
        msg = q.message
        if not isinstance(msg, Message) or msg.chat.id != q.from_user.id:
            return
        if text is not None:
            await self.app.quietly(self.app.bot.edit_message_text(
                text=text, chat_id=msg.chat.id, message_id=msg.message_id, reply_markup=None))
        else:
            await self.app.quietly(self.app.bot.edit_message_reply_markup(
                chat_id=msg.chat.id, message_id=msg.message_id, reply_markup=None))

    async def _agree(self, q: CallbackQuery, uid: int, decision: str) -> Optional[str]:
        if decision == access.TERMS:
            async with self.store.lock:
                self.store.accept_terms(uid)
            await self._drop_keyboard(q)
            # The welcome /start gives an allowed user: their own limits and the welcome line.
            await self.app.quietly(self.app.bot.send_message(uid, self.app.welcome(uid)))
            return admin_ui.TERMS_OK_ALERT
        if decision == access.OK:
            await self._drop_keyboard(q)
            return admin_ui.TERMS_OK_ALERT
        return admin_ui.denial_alert(decision, self.store.settings)

    async def _request(self, q: CallbackQuery, uid: int, decision: str) -> Optional[str]:
        if decision == access.PENDING:
            return admin_ui.denial_alert(access.PENDING)
        if decision != access.REQUEST:
            await self._drop_keyboard(q)
            return admin_ui.denial_alert(decision, self.store.settings) if decision != access.OK \
                else admin_ui.TERMS_OK_ALERT
        async with self.store.lock:
            ok, why = self.store.request_access(uid)
        if not ok:
            return {"too_soon": admin_ui.REQUEST_SOON_ALERT, "full": admin_ui.REQUESTS_FULL_ALERT,
                    "pending": admin_ui.denial_alert(access.PENDING)}.get(
                why, admin_ui.denial_alert(decision, self.store.settings))
        log.info("access request from user id %s", uid)
        await self._drop_keyboard(q, admin_ui.PENDING_HTML)
        await self.notify_request(uid)
        return admin_ui.REQUEST_SENT_ALERT

    async def notify_request(self, uid: int) -> None:
        """Tell every staff member with the users permission about a new request."""
        text, kb = admin_ui.request_notice(uid, self.store.entry(uid), self.store.now())
        staff = [u for u, _ in self.store.users_by("staff") if self.store.perm(u, "users")]
        sent = []
        for sid in staff:
            if (self.store.users.get(sid) or {}).get("blocked"):
                continue
            m = await self.app.quietly(self.app.bot.send_message(sid, text, reply_markup=kb))
            if isinstance(m, Message):
                sent.append((sid, m.message_id))
        if sent:
            if len(self.req_msgs) > REQUEST_NOTICES_MAX:
                self.req_msgs.pop(next(iter(self.req_msgs)))
            self.req_msgs[uid] = sent

    async def _joined(self, q: CallbackQuery, uid: int, decision: str) -> Optional[str]:
        now = time.monotonic()
        if now - self.joined_at.get(uid, -math.inf) < JOIN_RECHECK:
            return admin_ui.JOIN_WAIT_ALERT
        if len(self.joined_at) > CACHE_MAX:
            self.joined_at.clear()
        self.joined_at[uid] = now
        member = await self.is_member(uid, force=True) if self.store.needs_membership(uid) else None
        decision = self.store.access(uid, member)
        if decision == access.NEED_MEMBER:
            return admin_ui.NOT_MEMBER_ALERT
        await self._drop_keyboard(q)
        if decision == access.OK:
            return admin_ui.TERMS_OK_ALERT
        if decision in (access.TERMS, access.REQUEST, access.PENDING):
            text, kb = admin_ui.denial(decision, self.store.settings)
            await self.app.quietly(self.app.bot.send_message(uid, text, reply_markup=kb))
            return None
        return admin_ui.denial_alert(decision, self.store.settings)

    # ------------------------------------------------------------ the panel

    def state(self, uid: int) -> dict:
        return self.views.setdefault(uid, {"view": "home", "tab": "s", "page": 0, "target": None})

    def jobs_info(self) -> list[dict]:
        out = []
        now = time.time()
        for job in jq.active_jobs(self.app.cfg.jobs_dir):
            owner = job.spec.get("user_id")
            size = job.spec.get("ipa_size")
            out.append({"tag": ui.tag_of(job.id),
                        "state": "cancelling" if job.cancel_requested() else job.state,
                        "uid": owner if isinstance(owner, int) else None,
                        "size": size if isinstance(size, int) and not isinstance(size, bool) else 0,
                        "age": max(0.0, now - job.created),
                        "staff": isinstance(owner, int) and self.store.is_staff(owner),
                        "group": access.is_group_chat(job.spec.get("chat_id"))})
        return out

    def find_job(self, tag: str) -> Optional[jq.Job]:
        for job in jq.active_jobs(self.app.cfg.jobs_dir):
            if ui.tag_of(job.id) == tag:
                return job
        return None

    def bcast_view(self, uid: int) -> dict:
        d = dict(self.drafts.get(uid) or {})
        b = self.bcast
        # The sender sees how their last broadcast went until they write a new message: a new
        # draft brings back its preview, audience and Send (a second broadcast is always possible).
        if b is not None and (b.get("running") or (b.get("by") == uid and not d.get("text"))):
            d.update({k: b[k] for k in ("running", "sent", "failed", "blocked", "total", "done", "stopped")})
        if d.get("text") and not d.get("running"):
            d["counts"] = {k: len(self.store.broadcast_targets(v)) for k, v in admin_ui.BC_AUD.items()}
        return d

    def ctx(self, uid: int, notice=None) -> admin_ui.AdminCtx:
        st = self.state(uid)
        view = st["view"]
        free = None
        if view in ("st", "home"):
            try:
                free = self.app_free_bytes() / GB
            except Exception:
                free = None
        jobs = self.jobs_info() if view in ("st", "home", "jobc") else []
        return admin_ui.AdminCtx(
            actor=uid, role=self.store.role_of(uid), perms=self.perms(uid), settings=self.store.settings,
            hard=self.store.hard, owners=self.store.owners, users=self.store.users, now=self.store.now(),
            disk_free_gb=free, warnings=sorted(self.store.bad), channel_status=dict(self.channel_status),
            tab=st["tab"], page=st["page"], target=st["target"], group=st.get("group"),
            came_from=st.get("from", "us"),
            salvaged=self.store.salvaged, jobs=jobs, queue_now=len(jobs),
            stats=self.store.stats,
            audit=list(reversed(self.store.read_audit(20))) if view == "au" else [],  # oldest first
            broadcast=self.bcast_view(uid) if view in ("bc", "bconf") else {}, notice=notice)

    def app_free_bytes(self) -> int:
        from bot import janitor
        return janitor.free_bytes(self.app.cfg.jobs_dir)

    def render(self, uid: int, notice=None) -> tuple[str, InlineKeyboardMarkup]:
        st = self.state(uid)
        ctx = self.ctx(uid, notice)
        view = st["view"]
        if view == "prompt":
            code = (self.prompts.get(uid) or ("", 0))[0]
            return admin_ui.prompt(code, ctx, error=st.get("error"))
        if view == "bconf":
            return admin_ui.broadcast_confirm(ctx)
        if view == "jobc":
            return admin_ui.job_cancel_confirm(ctx, st.get("job") or "")
        if view == "gconf":
            return admin_ui.group_remove_confirm(ctx, st.get("group"))
        return admin_ui.render(view, ctx)

    async def show(self, uid: int, notice=None, new: bool = False, mid: Optional[int] = None) -> None:
        """Render the staff member's panel: edit it in place, or send a new one (new, or gone)."""
        try:
            text, kb = self.render(uid, notice)
        except Exception as e:
            log_failure("panel render failed", e)
            return
        bot = self.app.bot
        mid = mid if mid is not None else self.panels.get(uid)
        if mid is not None and not new:
            try:
                await bot.edit_message_text(text=text, chat_id=uid, message_id=mid, reply_markup=kb)
                self.panels[uid] = mid
                return
            except TelegramRetryAfter as e:
                self.app.hold(uid, e.retry_after)
                return
            except TelegramBadRequest as e:
                low = (e.message or "").lower()
                if "not modified" in low:
                    self.panels[uid] = mid
                    return
                log.info("panel edit failed: %s", type(e).__name__)
            except Exception as e:
                log.info("panel edit failed: %s", type(e).__name__)
                return
        elif mid is not None and new:
            await self.app.quietly(bot.edit_message_reply_markup(chat_id=uid, message_id=mid, reply_markup=None))
        try:
            m = await bot.send_message(uid, text, reply_markup=kb)
            self.panels[uid] = m.message_id
        except Exception as e:
            log.info("panel send failed: %s", type(e).__name__)

    async def cmd_admin(self, m: Message) -> None:
        uid = m.from_user.id
        if not self.store.is_staff(uid):  # the middleware already refused non-staff; belt and braces
            return
        self.prompts.pop(uid, None)
        st = self.state(uid)
        st.update(view="home", page=0, error=None)
        if self.store.channels() and not self.channel_status:
            await self.check_channels()
        await self.show(uid, new=True)

    # ------------------------------------------------------------ prompts

    def prompt_perm(self, code: str) -> str:
        if code.startswith("l"):
            return "settings"
        return PROMPT_PERMS.get(code, "settings")

    async def has_prompt(self, m: Message) -> bool:
        """Filter: this staff member has an open panel prompt (still allowed and not expired)."""
        uid = m.from_user.id if m.from_user else None
        p = self.prompts.get(uid) if uid is not None else None
        if p is None:
            return False
        code, until = p
        if time.monotonic() > until or not self.store.perm(uid, self.prompt_perm(code)):
            self.prompts.pop(uid, None)
            if self.state(uid)["view"] == "prompt":
                self.state(uid)["view"] = "home"
            return False
        if await self.passes_prompt(m, code):
            # Not an answer: the staff member went back to using the bot. The prompt closes (its
            # panel says so) and the message is handled as usual.
            self.close_prompt(uid)
            if uid in self.panels:
                await self.show(uid, notice=PROMPT_CLOSED)
            return False
        return True

    async def passes_prompt(self, m: Message, code: str) -> bool:
        """A message an open prompt must not take: a command message other than /cancel and
        /admin (/start, /status, /library, reply commands), or a file or photo for a prompt that
        wants text. The channel and add-user prompts still take a forward (whatever it holds:
        a forwarded .ipa must never start a job)."""
        if m.forward_origin is not None and code in FORWARD_PROMPTS:
            return False
        text = m.text
        if isinstance(text, str):
            if not text.lstrip().startswith("/"):
                return False
            names = cmds.tokenize(text, await self.app.bot_usernames())
            return bool(names) and names[0] not in ("cancel", "admin")
        return True

    def open_prompt(self, uid: int, code: str) -> None:
        self.prompts[uid] = (code, time.monotonic() + PROMPT_TTL)
        st = self.state(uid)
        st["back"] = st["view"] if st["view"] != "prompt" else st.get("back", "home")
        st.update(view="prompt", error=None)

    def close_prompt(self, uid: int, view: Optional[str] = None) -> None:
        self.prompts.pop(uid, None)
        st = self.state(uid)
        st.update(view=view or st.get("back") or "home", error=None)

    async def on_prompt(self, m: Message) -> None:
        """The answer to an open panel prompt (any message: text, a forward, a document)."""
        uid = m.from_user.id
        code = self.prompts[uid][0]
        text = (m.text or "").strip()
        low = text.lower().split("@")[0]
        if low in ("/cancel",):
            self.close_prompt(uid)
            await self.show(uid, new=True)
            return
        if low == "/admin":
            await self.cmd_admin(m)
            return
        notice, error = None, None
        async with self.store.lock:
            if code == "ch":
                notice, error = await self.add_channel(uid, m, text)
            elif code == "uf":
                target = self.store.find_user(text)
                if target is None:
                    error = "No one with that id or username has used the bot."
                else:
                    self.close_prompt(uid, "card")
                    self.state(uid)["target"] = target
            elif code == "ua":
                notice, error = await self.add_user(uid, m, text)
            elif code == "mt":
                if not text:
                    error = "Send the text as a message."
                else:
                    ok, why = self.store.set_setting(uid, ("maintenance", "text"), text)
                    error = None if ok else WHY.get(why, WHY["bad"])
                    notice = "Maintenance text saved." if ok else None
            elif code == "tw":
                ok, why = self.store.set_setting(uid, ("texts", "welcome_extra"), text) if text else (False, "bad")
                error = None if ok else WHY.get(why, WHY["bad"])
                notice = "Welcome line saved." if ok else None
            elif code == "bc":
                draft = admin_ui.clean_broadcast(m.text or "")
                if draft is None:
                    error = f"Send plain text, 1 to {admin_ui.BROADCAST_MAX} characters."
                else:
                    d = self.drafts.setdefault(uid, {"audience": "u"})
                    d["text"] = draft
            elif code.startswith("l") and code[1:] in admin_ui.LIMIT_KEYS:
                key = code[1:]
                v = admin_ui.parse_limit(key, text, self.store.hard)
                if v is None:
                    lo, hi = admin_ui.limit_bounds(key, self.store.hard)
                    error = f"Send a number from {lo} to {hi}."
                else:
                    ok, why = self.store.set_setting(uid, self.limit_path(key), v)
                    error = None if ok else WHY.get(why, WHY["bad"])
        if error is not None:
            self.state(uid)["error"] = error
            await self.show(uid, new=True)
            return
        if uid in self.prompts:
            self.close_prompt(uid)
        await self.show(uid, notice=notice, new=True)

    @staticmethod
    def limit_path(key: str) -> tuple:
        tier, fld = admin_ui.LIMIT_KEYS[key]
        return ("limits", "queue") if tier == "queue" else ("limits", tier, fld)

    async def add_channel(self, uid: int, m: Message, text: str) -> tuple[Optional[str], Optional[str]]:
        """A forwarded channel post, @username or id: resolve it, check the bot is an admin there,
        keep its id, title and invite link. Returns (notice, error)."""
        bot = self.app.bot
        ref: Any = None
        origin = getattr(m, "forward_origin", None)
        if origin is not None and getattr(origin, "type", None) in ("channel", "chat"):
            chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
            ref = getattr(chat, "id", None)
        elif text.startswith("@") and 2 <= len(text) <= 33:
            ref = text
        elif text.lstrip("-").isdigit() and len(text) <= 20:
            ref = int(text)
        if ref is None:
            return None, "Forward a post from the channel, or send its @username or id."
        try:
            chat = await bot.get_chat(ref)
        except Exception as e:
            log.info("channel lookup failed: %s", type(e).__name__)
            return None, "I can't see that channel. Add the bot to it as an admin first."
        if getattr(chat, "type", None) not in ("channel", "supergroup"):
            return None, "That is not a channel."
        try:
            me = await bot.get_chat_member(chat.id, bot.id)
            admin_ok = _status(me) in ("creator", "administrator")
        except Exception as e:
            log.info("channel admin check failed: %s", type(e).__name__)
            admin_ok = False
        if not admin_ok:
            return None, "The bot is not an admin in that channel yet. Make it an admin, then try again."
        link = getattr(chat, "invite_link", None) or ""
        if not link and getattr(chat, "username", None):
            link = f"https://t.me/{chat.username}"
        if not link:
            exported = await self.app.quietly(bot.export_chat_invite_link(chat.id))
            link = exported if isinstance(exported, str) else ""
        ok, why = self.store.add_channel(uid, chat.id, chat.title or str(chat.id), link)
        if not ok:
            return None, WHY.get(why, WHY["bad"])
        self.channel_status[chat.id] = "ok"
        self.member_cache.clear()
        self.close_prompt(uid, "ch")
        return "Channel added.", None

    async def add_user(self, uid: int, m: Message, text: str) -> tuple[Optional[str], Optional[str]]:
        origin = getattr(m, "forward_origin", None)
        target = None
        if origin is not None:
            if getattr(origin, "type", None) == "user" and getattr(origin, "sender_user", None):
                target = origin.sender_user.id
            else:
                return None, "Their privacy settings hide who they are. Send their id instead."
        elif text.isdigit() and len(text) <= 16:
            target = int(text)
        else:
            target = self.store.find_user(text) if text.startswith("@") else None
        if target is None or not 0 < target < 10 ** 16:
            return None, "Send their numeric id, their @username, or forward a message from them."
        ok, why = self.store.set_role(uid, target, access.USER)
        if not ok:
            return None, WHY.get(why, WHY["bad"])
        self.note_role(target, access.USER)
        self.stop_broadcast_of(target)
        self.close_prompt(uid, "card")
        self.state(uid)["target"] = target
        await self.app.set_menu(target)
        return "They can use the bot now.", None

    # ------------------------------------------------------------ panel buttons

    async def on_button(self, q: CallbackQuery) -> None:
        answer, alert = None, False
        try:
            answer, alert = await self.press(q)
        except Exception as e:
            log_failure("panel button failed", e)
        await self.app.quietly(q.answer(answer or None, show_alert=alert))

    async def press(self, q: CallbackQuery) -> tuple[Optional[str], bool]:
        uid = q.from_user.id
        msg = q.message
        if not isinstance(msg, Message) or msg.chat.id != uid:
            return None, False  # panels live in the staff member's own private chat
        parsed = admin_ui.parse(q.data)
        if parsed is None:
            return admin_ui.STALE_ALERT, True
        verb, args = parsed
        if not self.store.is_staff(uid):
            # demoted while the panel was open (the middleware refuses non-staff before this)
            self.panels.pop(uid, None)
            await self.app.quietly(self.app.bot.edit_message_reply_markup(
                chat_id=uid, message_id=msg.message_id, reply_markup=None))
            return admin_ui.NO_ACCESS_ALERT, True
        perm = admin_ui.perm_for(verb, args)
        st = self.state(uid)
        on_panel = self.panels.get(uid) == msg.message_id
        if perm is not None and not self.store.perm(uid, perm):
            self.prompts.pop(uid, None)
            st.update(view="home", error=None)
            await self.show(uid, mid=msg.message_id)
            return admin_ui.NO_ACCESS_ALERT, True
        if not on_panel and verb in ("ra", "rd", "rb"):
            # a request notice: answer it there, the panel is not involved
            alert = await self.answer_request(uid, verb, int(args[0]))
            return alert, alert is not None and alert != admin_ui.DONE_ALERT
        if not on_panel and verb in ("ga", "gi"):
            # the 'You added me to a group' message: answered there, the panel is not involved
            async with self.store.lock:
                notice, alert = self.answer_group(uid, verb, int(args[0]))
            here = (uid, msg.message_id)
            if here not in self.group_msgs.get(int(args[0]), []):  # sent before a restart
                self.group_msgs.setdefault(int(args[0]), []).append(here)
            await self.mark_group_msgs(int(args[0]), notice)
            if verb == "ga" and notice == "allowed":
                self.check_group_soon(int(args[0]))
            if verb == "gi" and notice == "ignored":
                await self.leave_ignored(int(args[0]))
            return (alert, True) if alert else (admin_ui.DONE_ALERT, False)
        if not on_panel and verb == "uc":
            # 👤 Card on a request notice: the card opens as a new panel. The notice stays a
            # notice (answering the request later edits it, and must never edit a panel).
            self.prompts.pop(uid, None)
            st.update(view="card", target=int(args[0]), error=None, **{"from": "rq"})
            await self.show(uid, new=True)
            return None, False
        if verb == "x":
            self.prompts.pop(uid, None)
            self.panels.pop(uid, None)
            await self.app.quietly(self.app.bot.delete_message(uid, msg.message_id))
            return None, False
        async with self.store.lock:
            notice, alert = await self.do(uid, verb, args)
        await self.show(uid, notice=notice, mid=msg.message_id)
        return (alert, True) if alert else (None, False)

    async def do(self, uid: int, verb: str, args: list[str]) -> tuple[Optional[str], Optional[str]]:
        """One panel press, already allowed by its permission. Returns (notice, alert)."""
        st = self.state(uid)
        s = self.store
        if verb not in ("pc",) and uid in self.prompts:
            self.prompts.pop(uid, None)   # any other button leaves the prompt
        st["error"] = None
        if verb == "h":
            st["view"] = "home"
        elif verb == "v":
            st.update(view=args[0], page=0)
            if args[0] == "ch":
                await self.check_channels()
        elif verb in ("gm", "um", "mr", "dr", "tm", "mo"):
            path, value = {
                "gm": (("access", "guests"), admin_ui.GUEST_CODES.get(args[0])),
                "um": (("access", "users_need_membership"), args[0] == "1"),
                "mr": (("access", "membership_rule"), args[0]),
                "dr": (("access", "deny_reply"), admin_ui.DENY_CODES.get(args[0])),
                "tm": (("access", "terms"), args[0] == "1"),
                "mo": (("maintenance", "on"), args[0] == "1"),
            }[verb]
            ok, why = s.set_setting(uid, path, value)
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            self.member_cache.clear()
            if verb == "gm":
                await self.default_menu()
        elif verb == "fc":
            ok, why = s.set_setting(uid, ("features", args[0]), admin_ui.AUD_CODES[args[1]])
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb == "lm":
            ok, why = s.set_setting(uid, self.limit_path(args[0]), int(args[1]))
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb == "lp":
            self.open_prompt(uid, "l" + args[0])
        elif verb in PROMPT_OF_VERB:
            self.open_prompt(uid, PROMPT_OF_VERB[verb])
        elif verb == "pc":
            self.close_prompt(uid)
        elif verb == "cx":
            ok, why = s.remove_channel(uid, int(args[0]))
            self.channel_status.pop(int(args[0]), None)
            self.member_cache.clear()
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb == "cr":
            await self.check_channels()
            return "Checked.", None
        elif verb == "tc":
            ok, why = s.set_setting(uid, ("texts", "welcome_extra"), "")
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb == "ul":
            st.update(view="us", tab=args[0], page=int(args[1]))
        elif verb == "rl":
            st.update(view="rq", page=int(args[0]))
        elif verb == "uc":
            if st["view"] in ("rq", "us"):
                st["from"] = st["view"]         # the card's Back returns to this list
            st.update(view="card", target=int(args[0]))
        elif verb == "ur":
            target = int(args[0])
            st.update(view="card", target=target)
            ok, why = s.set_role(uid, target, admin_ui.ROLE_CODES[args[1]])
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            self.note_role(target, admin_ui.ROLE_CODES[args[1]])
            self.stop_broadcast_of(target)
            await self.app.set_menu(target)
        elif verb == "ub":
            target = int(args[0])
            st.update(view="card", target=target)
            ok, why = s.set_banned(uid, target, args[1] == "1")
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            self.stop_broadcast_of(target)
            await self.app.set_menu(target)
        elif verb == "uz":
            target = int(args[0])
            st.update(view="card", target=target)
            ok, why = s.reset_today(uid, target)
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb in ("ra", "rd", "rb"):
            alert = await self.answer_request(uid, verb, int(args[0]), locked=True)
            if st["view"] not in ("card", "rq"):
                st["view"] = "rq"
            return None, (alert if alert != admin_ui.DONE_ALERT else None)
        elif verb == "jc":
            st.update(view="jobc", job=args[0])
        elif verb == "jk":
            st["view"] = "st"
            job = self.find_job(args[0])
            if job is None:
                return None, "That job is no longer active."
            owner = job.spec.get("user_id")
            if not s.can_cancel(uid, owner if isinstance(owner, int) else 0):
                return None, admin_ui.NO_ACCESS_ALERT
            job.request_cancel()
            s.audit(uid, "cancel", owner if isinstance(owner, int) else None)
            log.info("job %s: cancelled from the control panel", job.id)
            return "Cancelled. Its owner is told.", None
        elif verb == "ba":
            d = self.drafts.setdefault(uid, {"audience": "u"})
            d["audience"] = args[0]
            st["view"] = "bc"
        elif verb == "bq":
            if not (self.drafts.get(uid) or {}).get("text"):
                st["view"] = "bc"
                return None, "Write the message first."
            st["view"] = "bconf"
        elif verb == "bs":
            st["view"] = "bc"
            return None, self.start_broadcast(uid)
        elif verb == "bx":
            st["view"] = "bc"
            if self.bcast is not None and self.bcast.get("running"):
                self.bcast["stop"] = True
                return "Stopping…", None
        elif verb == "bd":
            self.drafts.pop(uid, None)
            st["view"] = "bc"
        elif verb in ("ge", "gl"):
            ok, why = s.set_setting(uid, ("groups", "enabled" if verb == "ge" else "leave_unknown"), args[0] == "1")
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            st["view"] = "gr"
        elif verb == "gc":
            st.update(view="gcard", group=int(args[0]))
        elif verb in ("gq", "gd", "gp"):
            gid = int(args[0])
            st.update(view="gcard", group=gid)
            key, value = {"gq": ("rule", admin_ui.GROUP_RULE_CODES.get(args[1])),
                          "gd": ("deliver", admin_ui.GROUP_DELIVER_CODES.get(args[1])),
                          "gp": ("paused", args[1] == "1")}[verb]
            ok, why = s.set_group(uid, gid, key, value)
            if not ok:
                return None, WHY.get(why, WHY["bad"])
        elif verb == "gx":
            st.update(view="gconf", group=int(args[0]))
        elif verb == "gk":
            gid = int(args[0])
            st.update(view="gr", group=None)
            ok, why = s.remove_group(uid, gid)
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            log.info("group %s removed from the control panel; leaving it", gid)
            await self.app.quietly(self.app.bot.leave_chat(gid))
            return "Removed. The bot left the group.", None
        elif verb in ("ga", "gi"):
            gid = int(args[0])
            st["view"] = "gr"
            outcome, alert = self.answer_group(uid, verb, gid)
            if alert:
                return None, alert
            await self.mark_group_msgs(gid, outcome)
            if verb == "ga":
                self.check_group_soon(gid)
                return "Allowed.", None
            if outcome == "ignored":
                await self.leave_ignored(gid)
                return "Ignored. The bot left the group.", None
            return "Ignored.", None
        elif verb == "wc":
            users_bad = access.USERS_FILE in s.bad
            if not s.clear_bad(uid):
                return None, admin_ui.NO_ACCESS_ALERT
            done = "The current state is saved; the bot works for everyone again."
            if users_bad:
                done += " " + admin_ui.salvage_text(s.salvaged, done=True)
            return done, None
        return None, None

    # ------------------------------------------------------------ groups

    def answer_group(self, uid: int, verb: str, gid: int) -> tuple[Optional[str], Optional[str]]:
        """Allow (ga) or ignore (gi) a pending group. Caller holds the store lock. Returns
        (outcome 'allowed' / 'ignored' / 'gone', alert or None)."""
        s = self.store
        pend = next((p for p in s.pending_groups() if p["id"] == gid), None)
        if verb == "ga":
            if pend is None and s.group(gid) is None:
                return "gone", "That group is no longer waiting."
            ok, why = s.allow_group(uid, gid, (pend or {}).get("title") or "")
            if not ok:
                return None, WHY.get(why, WHY["bad"])
            log.info("group %s allowed from the control panel", gid)
            return "allowed", None
        ok, why = s.remove_pending_group(uid, gid)
        if not ok:
            return ("gone", "That group is no longer waiting.") if why == "none" else (None, WHY.get(why, WHY["bad"]))
        return "ignored", None

    async def leave_ignored(self, gid: int) -> None:
        """🚫 Ignore on a pending group: the bot leaves it too (no other screen could make it leave
        later). Never an allowed group (allowed from another message meanwhile)."""
        if self.store.group(gid) is not None:
            return
        log.info("pending group %s ignored from the control panel; leaving it", gid)
        await self.app.quietly(self.app.bot.leave_chat(gid))

    def check_group_soon(self, gid: int) -> None:
        """Record in the background whether the bot sees every message there (it takes the store
        lock, so never awaited under it)."""
        task = asyncio.create_task(self.app.check_group_read(gid))
        self.app.tasks.add(task)
        task.add_done_callback(self.app.tasks.discard)

    async def send_group_added(self, uid: int, gid: int, title: str) -> None:
        """'You added me to a group' with Allow / Ignore, in the staff member's private chat."""
        text, kb = admin_ui.group_added(gid, title)
        m = await self.app.quietly(self.app.bot.send_message(uid, text, reply_markup=kb))
        if isinstance(m, Message):
            if len(self.group_msgs) > 50:
                self.group_msgs.pop(next(iter(self.group_msgs)))
            self.group_msgs.setdefault(gid, []).append((uid, m.message_id))
            self.group_msgs[gid] = self.group_msgs[gid][-5:]

    async def mark_group_msgs(self, gid: int, outcome: Optional[str]) -> None:
        """The 'You added me' messages for gid say how it was answered, without buttons."""
        if outcome is None:
            return
        title = next((g.get("title") for g in self.store.groups() + self.store.pending_groups()
                      if g["id"] == gid), "")
        text = admin_ui.group_added_done(gid, title, outcome)
        if outcome == "ignored" and "left" not in admin_ui.group_added_done(0, "", outcome):
            text += "\n<i>I left the group.</i>"
        for chat, mid in self.group_msgs.pop(gid, []):
            await self.app.quietly(self.app.bot.edit_message_text(text=text, chat_id=chat, message_id=mid,
                                                                  reply_markup=None))

    async def answer_request(self, uid: int, verb: str, target: int, locked: bool = False) -> Optional[str]:
        """Approve (ra), deny (rd) or deny and ban (rb) target's request. Tells the requester
        (approval always, a denial only when refused people get a message) and marks the
        request notices answered. Returns an alert, or DONE_ALERT."""
        s = self.store
        entry = s.entry(target)
        if verb == "ra":
            ok, why = s.approve(uid, target)
        else:
            ok, why = s.deny(uid, target, ban=verb == "rb")
        if not ok:
            if why == "none":
                await self.mark_requests(target, entry, "gone")
            return WHY.get(why, WHY["bad"])
        outcome = {"ra": "approved", "rd": "denied", "rb": "banned"}[verb]
        if verb == "ra":
            self.note_role(target, access.USER)
            await self.app.quietly(self.app.bot.send_message(target, admin_ui.APPROVED_HTML))
            await self.app.set_menu(target)
        elif s.settings["access"]["deny_reply"] == "message":
            await self.app.quietly(self.app.bot.send_message(target, admin_ui.DENIED_HTML))
        await self.mark_requests(target, entry, outcome, s.entry(uid).get("name"))
        return admin_ui.DONE_ALERT

    async def mark_requests(self, target: int, entry: dict, outcome: str, by_name=None) -> None:
        text = admin_ui.request_done(target, entry, outcome, by_name)
        for chat, mid in self.req_msgs.pop(target, []):
            await self.app.quietly(self.app.bot.edit_message_text(text=text, chat_id=chat, message_id=mid,
                                                                  reply_markup=None))

    async def default_menu(self) -> None:
        """Strangers see the command menu only while guests may use the bot."""
        bot = self.app.bot
        if self.store.settings["access"]["guests"] == "none":
            await self.app.quietly(bot.delete_my_commands(scope=BotCommandScopeAllPrivateChats()))
        else:
            await self.app.quietly(bot.set_my_commands(
                [BotCommand(command=c, description=d) for c, d in self.app.menu],
                scope=BotCommandScopeAllPrivateChats()))

    # ------------------------------------------------------------ broadcast

    def start_broadcast(self, uid: int) -> Optional[str]:
        """Start sending the draft (one broadcast at a time). Returns an alert, or None."""
        if not self.store.perm(uid, "broadcast"):
            return admin_ui.NO_ACCESS_ALERT  # the role changed while this press waited for the lock
        d = self.drafts.get(uid) or {}
        text = admin_ui.clean_broadcast(d.get("text") or "")
        if text is None:
            return "Write the message first."
        if self.bcast is not None and self.bcast.get("running"):
            return "A broadcast is already being sent. Wait for it, or stop it."
        audience = admin_ui.BC_AUD.get(d.get("audience"), "users")
        targets = self.store.broadcast_targets(audience)
        self.bcast = {"by": uid, "running": True, "done": False, "stopped": False, "stop": False,
                      "sent": 0, "failed": 0, "blocked": 0, "total": len(targets), "audience": audience}
        self.drafts.pop(uid, None)
        self.bcast_task = asyncio.create_task(self.run_broadcast(uid, text, targets))
        self.app.tasks.add(self.bcast_task)
        self.bcast_task.add_done_callback(self.app.tasks.discard)
        return None

    async def run_broadcast(self, uid: int, text: str, targets: list[int]) -> None:
        b = self.bcast
        bot = self.app.bot
        last = time.monotonic()
        try:
            for target in targets:
                if b.get("stop") or not self.store.perm(uid, "broadcast"):
                    b["stopped"] = True  # stopped, or its sender lost the permission (demoted, banned)
                    break
                entry = self.store.users.get(target) or {}
                if entry.get("banned") and not self.store.is_owner(target):
                    continue  # banned since the list was made
                for attempt in range(BROADCAST_RETRIES + 1):
                    if b.get("stop") or not self.store.perm(uid, "broadcast"):
                        break  # re-checked before every send, retries after a RetryAfter wait too
                    try:
                        await bot.send_message(target, text, parse_mode=None)
                        b["sent"] += 1
                    except TelegramRetryAfter as e:
                        if attempt < BROADCAST_RETRIES:
                            await asyncio.sleep(min(float(e.retry_after), 60.0))
                            continue
                        b["failed"] += 1
                    except TelegramForbiddenError:
                        b["blocked"] += 1
                        self.store.mark_blocked(target)
                    except Exception as e:
                        log.info("broadcast message failed: %s", type(e).__name__)
                        b["failed"] += 1
                    break
                if b.get("stop") or not self.store.perm(uid, "broadcast"):
                    b["stopped"] = True
                    break
                await asyncio.sleep(self.rate)
                if time.monotonic() - last >= self.progress_every:
                    last = time.monotonic()
                    await self.progress(uid)
        finally:
            b["running"] = False
            b["done"] = True
            self.store.audit(uid, "broadcast", None,
                             f"{b['audience']} sent={b['sent']} failed={b['failed']} blocked={b['blocked']}"
                             + (" stopped" if b["stopped"] else ""))
            log.info("broadcast finished: sent=%d failed=%d blocked=%d stopped=%s",
                     b["sent"], b["failed"], b["blocked"], b["stopped"])
            await self.progress(uid)

    def stop_broadcast_of(self, uid: int) -> None:
        """uid's role just changed: a broadcast they are sending stops if they lost the permission
        (run_broadcast also re-checks before every message)."""
        b = self.bcast
        if b is not None and b.get("running") and b.get("by") == uid and not self.store.perm(uid, "broadcast"):
            b["stop"] = True

    async def progress(self, uid: int) -> None:
        """Show the broadcast on its sender's panel while they look at it."""
        if self.state(uid)["view"] == "bc" and uid in self.panels and self.store.is_staff(uid):
            await self.show(uid)
