"""The control panel: texts, keyboards and the adm: callback grammar, plus the access-gate
messages a non-ok user sees (denials, terms, requests).

Pure functions only: no I/O, no network, no clock (the caller passes now). bot/admin.py gathers
the facts (settings, the users registry, the queue, stats, audit) into an AdminCtx and asks
render() for one view. Every dynamic value is escaped with ui.e, every list is paged or cut with
ui.fit_lines, and every text stays under Telegram's 4096 limit with 5000 users and hostile names.

Three output kinds, never mixed:
  * HTML messages (render, prompt, denial, request_notice, ...) for parse_mode HTML;
  * *_alert / *_ALERT: plain text <= 200 characters for callback answers;
  * clean_broadcast(): plain text sent WITHOUT parse_mode.

Callback data:
  adm:<verb>[:<a>[:<b>]]  panel buttons (staff only; the middleware drops them for everyone else)
  acc:<verb>              gate buttons pressed by non-staff: rq (ask for access), jn (I joined),
                          ok (I agree)
Neither prefix can match ui.CB_RE (its tag is 6 hex characters). Every builder checks its own
output with parse(), and every callback is at most 64 bytes with 16-digit ids.
Hiding a button is cosmetic: the caller re-checks role and permission on every press.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import access
from bot import ui
from bot.ui import e, clip, ulen, fit_lines

MAX_TEXT = 4096
TARGET_TEXT = 3800
MAX_ALERT = 200
PAGE = 8                    # users per page
MAX_CHANNELS = 5
BROADCAST_MAX = 2000
NAME_MAX = 32
DAY = 86400

PREFIX = "adm"
GATE_PREFIX = "acc"

# ---------- codes shared with bot/admin.py ----------

# panel sections: code -> (button label, permission needed to open it)
SECTIONS: dict[str, tuple[str, str]] = {
    "acc": ("🔐 Access", "settings"),
    "ch": ("📢 Channels", "settings"),
    "ft": ("🧩 Features", "settings"),
    "lm": ("📏 Limits", "settings"),
    "us": ("👥 Users", "users"),
    "rq": ("🙋 Requests", "users"),
    "mt": ("🛠 Maintenance", "settings"),
    "st": ("📊 Stats & queue", "stats"),
    "bc": ("📣 Broadcast", "broadcast"),
    "au": ("📜 Audit", "audit"),
    "tx": ("✏️ Texts", "settings"),
    "gr": ("👪 Groups", "settings"),
}
GUEST_CODES = {"n": "none", "m": "members", "r": "request", "o": "open"}
AUD_CODES = {"e": "everyone", "u": "users", "s": "staff", "o": "owners"}
AUD_CYCLE = access.AUDIENCES
DENY_CODES = {"s": "silent", "m": "message"}
RULE_CODES = ("any", "all")
ROLE_CODES = {"a": "admin", "m": "manager", "u": "user", "n": None}   # n: remove the stored role
BC_AUD = {"e": "everyone", "u": "users", "s": "staff"}               # broadcast audiences
GROUP_RULE_CODES = {"m": "members", "r": "roles"}                    # a group's rule
GROUP_DELIVER_CODES = {"p": "private", "g": "group"}               # where its patched apps go
TABS = {"s": "Staff", "u": "Users", "b": "Banned", "r": "Requests", "g": "Recent guests"}
# limit keys: code -> (tier or "queue", field or None)
LIMIT_KEYS: dict[str, tuple[str, Optional[str]]] = {
    "uup": ("user", "upload_mb"), "udj": ("user", "daily_jobs"),
    "usg": ("user", "staging"), "uad": ("user", "addons"),
    "gup": ("guest", "upload_mb"), "gdj": ("guest", "daily_jobs"),
    "gsg": ("guest", "staging"), "gad": ("guest", "addons"),
    "q": ("queue", None),
}
LIMIT_FIELDS = {"upload_mb": ("Upload", "MB per file"), "daily_jobs": ("Daily jobs", "a day (0 = no limit)"),
                "staging": ("Apps at a time", ""), "addons": ("Add-ons", "per job")}
# prompt codes (the next text from that staff member answers it; /cancel drops it)
PROMPTS = ("ch", "uf", "ua", "mt", "bc", "tw") + tuple(f"l{k}" for k in LIMIT_KEYS)

ROLE_EMOJI = access.ROLE_EMOJI
ROLE_RANK = access.RANK
STAFF = access.STAFF_ROLES
GUEST = access.GUEST

_UID = r"[1-9][0-9]{0,15}"
_CHAT = r"-?[1-9][0-9]{0,15}"
_GID = r"-[1-9][0-9]{0,15}"          # a group id: always negative
_NUM = r"0|[1-9][0-9]{0,6}"
_TAG = r"[0-9a-f]{6}"
_FEATURE = r"[a-z]{1,12}"


def _alt(xs) -> str:
    return "|".join(re.escape(x) for x in xs)


# verb -> regexes of its arguments (all must fullmatch; the count must match)
VERBS: dict[str, tuple[str, ...]] = {
    "h": (),                                    # home
    "x": (),                                    # close the panel
    "v": (_alt(SECTIONS),),                     # open a section
    "gm": (_alt(GUEST_CODES),),                 # guests mode
    "um": ("0|1",),                             # users need membership: the value to set
    "mr": (_alt(RULE_CODES),),                  # membership rule
    "dr": (_alt(DENY_CODES),),                  # deny reply
    "tm": ("0|1",),                             # terms: the value to set
    "ca": (),                                   # add a channel (prompt)
    "cx": (_CHAT,),                             # remove a channel
    "cr": (),                                   # re-check the channels
    "fc": (_FEATURE, _alt(AUD_CODES)),          # set a feature's audience (the value to set)
    "lm": (_alt(LIMIT_KEYS), _NUM),             # set a limit (the value to set)
    "lp": (_alt(LIMIT_KEYS),),                  # type a limit (prompt)
    "ul": (_alt(TABS), _NUM),                   # users tab, page
    "uf": (),                                   # find a user (prompt)
    "ua": (),                                   # add a user (prompt)
    "uc": (_UID,),                              # user card
    "ur": (_UID, _alt(ROLE_CODES)),             # set role (n = remove)
    "ub": (_UID, "0|1"),                        # ban (1) / unban (0)
    "uz": (_UID,),                              # reset today's count
    "ra": (_UID,),                              # approve a request
    "rd": (_UID,),                              # deny a request
    "rb": (_UID,),                              # deny and ban
    "rl": (_NUM,),                              # requests page
    "mo": ("0|1",),                             # maintenance: the value to set
    "mp": (),                                   # maintenance text (prompt)
    "jc": (_TAG,),                              # cancel a job: ask
    "jk": (_TAG,),                              # cancel a job: confirmed
    "bp": (),                                   # broadcast text (prompt)
    "ba": (_alt(BC_AUD),),                      # broadcast audience
    "bq": (),                                   # broadcast: ask to confirm
    "bs": (),                                   # broadcast: send (confirmed)
    "bx": (),                                   # broadcast: stop
    "bd": (),                                   # broadcast: discard the draft
    "tp": (),                                   # welcome extra (prompt)
    "tc": (),                                   # welcome extra: clear
    "wc": (),                                   # owner: accept the state after a bad file (Store.clear_bad)
    "pc": (),                                   # cancel the open prompt
    "ge": ("0|1",),                             # groups: enabled (the value to set)
    "gl": ("0|1",),                             # groups: leave groups added by non-staff
    "gc": (_GID,),                              # group card
    "gq": (_GID, _alt(GROUP_RULE_CODES)),       # group rule
    "gd": (_GID, _alt(GROUP_DELIVER_CODES)),    # group delivery
    "gp": (_GID, "0|1"),                        # pause (1) / resume (0)
    "gx": (_GID,),                              # remove a group: ask
    "gk": (_GID,),                              # remove a group: confirmed (the bot leaves it)
    "ga": (_GID,),                              # allow a pending group
    "gi": (_GID,),                              # ignore a pending group
}
_VERB_RES = {v: tuple(re.compile(a) for a in args) for v, args in VERBS.items()}
GATE_VERBS = ("rq", "jn", "ok")

# verb -> permission needed (None: any staff; "section": the section's own permission)
VERB_PERMS: dict[str, Optional[str]] = {
    "h": None, "x": None, "v": "section", "pc": None,
    "gm": "settings", "um": "settings", "mr": "settings", "dr": "settings", "tm": "settings",
    "ca": "settings", "cx": "settings", "cr": "settings", "fc": "settings", "lm": "settings",
    "lp": "settings", "mo": "settings", "mp": "settings", "tp": "settings", "tc": "settings",
    "wc": "admins",  # owners only (access.PERMS["admins"]); the Store checks again
    "ul": "users", "uf": "users", "ua": "users", "uc": "users", "ub": "users", "uz": "users",
    "ra": "users", "rd": "users", "rb": "users", "rl": "users", "ur": "role",
    "jc": "cancel_any", "jk": "cancel_any",
    "bp": "broadcast", "ba": "broadcast", "bq": "broadcast", "bs": "broadcast", "bx": "broadcast",
    "bd": "broadcast",
    "ge": "settings", "gl": "settings", "gc": "settings", "gq": "settings", "gd": "settings",
    "gp": "settings", "gx": "settings", "gk": "settings", "ga": "settings", "gi": "settings",
}


def _fits(data: str) -> bool:
    return len(data.encode("utf-8", "surrogatepass")) <= 64


def parse(data) -> Optional[tuple[str, list[str]]]:
    """(verb, args) for well-formed adm: callback data, else None. Never raises."""
    if not isinstance(data, str) or not _fits(data):
        return None
    parts = data.split(":")
    if len(parts) < 2 or len(parts) > 4 or parts[0] != PREFIX:
        return None
    verb, args = parts[1], parts[2:]
    res = _VERB_RES.get(verb)
    if res is None or len(res) != len(args):
        return None
    if not all(r.fullmatch(a) for r, a in zip(res, args)):
        return None
    if verb == "fc" and args[0] not in access.FEATURES:
        return None
    return verb, args


def cb(verb: str, *args) -> str:
    """'adm:<verb>[:a[:b]]', checked with parse(); ValueError for anything parse() would refuse."""
    data = ":".join([PREFIX, verb] + [str(a) for a in args])
    if parse(data) is None:
        raise ValueError(f"bad admin callback {verb!r}")
    return data


def parse_gate(data) -> Optional[str]:
    """The verb (rq, jn, ok) of a gate callback 'acc:<verb>', else None. Never raises.
    'acc:ok:<uid>' (the group rights notice, ui.group_terms) is 'ok' too: gate_uid() gives the
    user it was addressed to."""
    if not isinstance(data, str) or not _fits(data):
        return None
    head, _, verb = data.partition(":")
    if head != GATE_PREFIX:
        return None
    if verb in GATE_VERBS:
        return verb
    v, _, uid = verb.partition(":")
    return v if v == "ok" and re.fullmatch(_UID, uid) else None


def gate_uid(data) -> Optional[int]:
    """The user id of an addressed gate callback 'acc:ok:<uid>' (only that user may press it),
    None for a plain gate callback or anything else."""
    if parse_gate(data) != "ok":
        return None
    parts = data.split(":")
    return int(parts[2]) if len(parts) == 3 else None


def gate_cb(verb: str, uid: Optional[int] = None) -> str:
    """'acc:<verb>', or 'acc:ok:<uid>' addressed to one user (group rights notice)."""
    if verb not in GATE_VERBS:
        raise ValueError(f"bad gate callback {verb!r}")
    if uid is None:
        return f"{GATE_PREFIX}:{verb}"
    data = f"{GATE_PREFIX}:{verb}:{uid}"
    if gate_uid(data) is None:
        raise ValueError(f"bad gate callback {verb!r}")
    return data


def perm_for(verb: str, args: list) -> Optional[str]:
    """The permission a press needs (None: any staff). For ur: admins for an admin role, managers
    for a manager role, users otherwise (access.set_role still checks the hierarchy)."""
    p = VERB_PERMS.get(verb)
    if p == "section":
        return SECTIONS[args[0]][1] if args and args[0] in SECTIONS else "settings"
    if p == "role":
        code = args[1] if len(args) > 1 else "n"
        return {"a": "admins", "m": "managers"}.get(code, "users")
    return p


def section_ok(code: str, perms) -> bool:
    s = SECTIONS.get(code)
    return bool(s) and s[1] in _perms(perms)


# ---------- helpers ----------

def _perms(p) -> frozenset:
    return frozenset(x for x in p if isinstance(x, str)) if isinstance(p, (set, frozenset, list, tuple)) else frozenset()


def _d(x) -> dict:
    return x if isinstance(x, dict) else {}


def _g(d, *keys, default=None):
    for k in keys:
        if not isinstance(d, dict) or k not in d:
            return default
        d = d[k]
    return d


def _i(x, default: int = 0) -> int:
    return x if isinstance(x, int) and not isinstance(x, bool) else default


def _n(x) -> Optional[float]:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=ui._plain(text, 60), callback_data=data)


def _kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def _name(entry, n: int = NAME_MAX) -> str:
    """Raw display name of a registry entry (untrusted; escape at render time)."""
    v = entry.get("name") if isinstance(entry, dict) else None
    v = " ".join(ui._clean(v).split()) if isinstance(v, str) else ""
    return (v[:n - 1] + "…" if len(v) > n else v) or "no name"


def _username(entry) -> str:
    v = entry.get("username") if isinstance(entry, dict) else None
    v = ui._clean(v).strip().lstrip("@") if isinstance(v, str) else ""
    return v[:NAME_MAX] if re.fullmatch(r"[A-Za-z0-9_]{1,32}", v[:NAME_MAX] or "-") else ""


def _when(t, now=None) -> str:
    """'2026-12-14 09:11 UTC' (and ' · 3d ago' with now); '—' when t is not a time."""
    v = _n(t)
    if v is None or v <= 0 or v > 1 << 40:
        return "—"
    s = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(v))
    nv = _n(now)
    if nv is not None:
        s += f" · {_ago(nv - v)}"
    return s


def _ago(sec) -> str:
    v = _n(sec)
    if v is None:
        return "?"
    s = max(int(v), 0)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < DAY:
        return f"{s // 3600}h ago"
    return f"{s // DAY}d ago"


def _settings(ctx: "AdminCtx") -> dict:
    return _d(ctx.settings)


def _sz(n) -> str:
    return ui._size(n)


def _plain(s, n: int = MAX_ALERT) -> str:
    return ui._plain(s, n)


# ---------- context ----------

@dataclass
class AdminCtx:
    """Everything one panel view needs, gathered by bot/admin.py (never file ids or job paths)."""
    actor: int = 0                          # the staff member looking at the panel
    role: str = "owner"                     # their CURRENT role: owner / admin / manager
    perms: frozenset = frozenset()          # their permissions (access)
    settings: dict = field(default_factory=dict)   # access.normalize() output
    hard: Optional[access.Hard] = None      # env hard limits (None: 1536 MB, 20 add-ons, queue 3)
    owners: frozenset = frozenset()         # env owner ids
    users: dict = field(default_factory=dict)      # Store.users {id (int or str): entry} (untrusted)
    now: float = 0.0
    disk_free_gb: Optional[float] = None
    warnings: list = field(default_factory=list)   # WARNINGS codes, or Store.bad file names
    channel_status: dict = field(default_factory=dict)  # channel id (int) -> ok / not_admin / error
    tab: str = "s"                          # users tab (TABS)
    page: int = 0
    target: Optional[int] = None            # the user shown on the card
    group: Optional[int] = None             # the group shown on the group card (a negative id)
    came_from: str = "us"                   # the list the card was opened from: us (Users) / rq (Requests)
    salvaged: Optional[dict] = None         # Store.salvaged: {entries, roles, bans} from users.json.bad
    jobs: list = field(default_factory=list)       # active jobs: {tag, state, uid, size, age, staff}
    queue_now: int = 0                      # queued + running
    stats: dict = field(default_factory=dict)      # Store.stats: {"YYYY-MM-DD": {jobs, ok, failed,
    #                                                 cancelled, users, reasons}}
    audit: list = field(default_factory=list)      # the last entries {t, by, act, target, detail}
    broadcast: dict = field(default_factory=dict)  # see _broadcast()
    notice: Optional[str] = None            # one-time line on top (plain text, escaped here)


def role_of(ctx: AdminCtx, uid) -> str:
    """The role shown for a user id: owner from env, else the registry's stored role, else guest."""
    if isinstance(uid, int) and uid in ctx.owners:
        return "owner"
    r = _entry(ctx, uid).get("role")
    return r if r in access.STORED_ROLES else GUEST


def _entry(ctx: AdminCtx, uid) -> dict:
    u = _d(ctx.users)
    v = u.get(uid) if uid in u else u.get(str(uid))
    return _d(v)


def _uid_ok(uid) -> bool:
    return isinstance(uid, int) and not isinstance(uid, bool) and 0 < uid < 10 ** 16


def _iter_users(ctx: AdminCtx):
    """(uid, entry) for every well-formed registry entry, plus the owners."""
    seen = set()
    for k, v in _d(ctx.users).items():
        if isinstance(k, int) and not isinstance(k, bool):
            k = str(k)
        if isinstance(k, str) and re.fullmatch(_UID, k) and isinstance(v, dict) and int(k) not in seen:
            uid = int(k)
            seen.add(uid)
            yield uid, v
    for o in sorted(ctx.owners):
        if _uid_ok(o) and o not in seen:
            yield o, {}


def counts(ctx: AdminCtx) -> dict:
    """{users, staff, banned, pending, guests, known} counted from the registry and the owners."""
    c = {"users": 0, "staff": 0, "banned": 0, "pending": 0, "guests": 0, "known": 0}
    for uid, ent in _iter_users(ctx):
        c["known"] += 1
        r = role_of(ctx, uid)
        if ent.get("banned") is True and r != "owner":
            c["banned"] += 1
        elif r in STAFF:
            c["staff"] += 1
        elif r == "user":
            c["users"] += 1
        else:
            c["guests"] += 1
            if _n(ent.get("req")):
                c["pending"] += 1
    return c


def tab_rows(ctx: AdminCtx, tab: str) -> list[tuple[int, dict]]:
    """(uid, entry) of one users tab, sorted (staff by rank, the rest by last seen, newest first)."""
    out = []
    for uid, ent in _iter_users(ctx):
        r = role_of(ctx, uid)
        banned = ent.get("banned") is True and r != "owner"
        if tab == "s" and r in STAFF and not banned:
            out.append((uid, ent))
        elif tab == "u" and r == "user" and not banned:
            out.append((uid, ent))
        elif tab == "b" and banned:
            out.append((uid, ent))
        elif tab == "r" and r == GUEST and not banned and _n(ent.get("req")):
            out.append((uid, ent))
        elif tab == "g" and r == GUEST and not banned and not _n(ent.get("req")):
            out.append((uid, ent))
    if tab == "s":
        out.sort(key=lambda x: (-ROLE_RANK[role_of(ctx, x[0])], x[0]))
    elif tab == "r":
        out.sort(key=lambda x: (_n(x[1].get("req")) or 0, x[0]))
    else:
        out.sort(key=lambda x: (-(_n(x[1].get("last")) or 0), x[0]))
    return out


def _can_act(ctx: AdminCtx, uid: int) -> bool:
    """Cosmetic hierarchy check (access enforces it): strictly above the target, never self/owners."""
    if uid == ctx.actor or uid in ctx.owners:
        return False
    return ctx.role in STAFF and ROLE_RANK.get(ctx.role, 0) > max(ROLE_RANK.get(role_of(ctx, uid), 0),
                                                                 ROLE_RANK[access.USER])


# ---------- denials, terms, requests (what non-staff see) ----------

TERMS_HTML = ("📜 <b>Before you start</b>\n\n"
              "Only patch apps and tweaks you have the right to modify.\n"
              "Your files are deleted after delivery; only your own saved library and presets are "
              "kept.\n\n<i>Tap ✅ I agree to continue.</i>")
CLOSED_HTML = "🔒 <b>This bot is private.</b>"
BANNED_HTML = "⛔ <b>You can't use this bot.</b>"
PENDING_HTML = "⏳ <b>Your request is waiting</b> — you'll get a message here when it's answered."
REQUEST_HTML = ("🔒 <b>This bot is private.</b>\n"
                "<i>Tap 🙋 Ask for access and the bot's admins will see your request.</i>")
NEED_MEMBER_HTML = "📢 <b>Join first</b> — this bot is for members of:"
REQUEST_SENT_ALERT = "🙋 Request sent. You'll get a message here when it's answered."
REQUEST_SOON_ALERT = "⏳ You already asked recently. Please wait for an answer."
REQUESTS_FULL_ALERT = "⏳ Too many requests are waiting right now. Please try again later."
NOT_MEMBER_ALERT = "📢 I can't see you in the channel yet. Join it, then tap ✅ I joined again."
JOIN_WAIT_ALERT = "⏳ Checking… tap again in a few seconds."
TERMS_OK_ALERT = "✅ Thanks! Send an .ipa to start."
NO_ACCESS_ALERT = "You no longer have access to this."
STALE_ALERT = "⌛ This panel is out of date. Send /admin for a fresh one."
DONE_ALERT = "✅ Done"
APPROVED_HTML = "✅ <b>You've got access.</b> Send /start to begin."
DENIED_HTML = "🚫 <b>Your request was declined.</b>"
_LINK_RE = re.compile(r"https://t\.me/[A-Za-z0-9_+/\-]{1,100}")  # as access.clean_channel

DECISIONS = access.DECISIONS


MAINT_DEFAULT = "The bot is under maintenance. Please try again later."


def maint_html(settings) -> str:
    """The maintenance text (escaped HTML, newlines kept), or the default one."""
    t = _g(settings, "maintenance", "text", default="")
    return ui.esc_ml(t if isinstance(t, str) else "", 1600) or e(MAINT_DEFAULT)


def channel_link(ch) -> Optional[str]:
    """The channel's https://t.me/ link when it is well formed, else None (bad URLs break sends)."""
    link = ch.get("link") if isinstance(ch, dict) else None
    return link if isinstance(link, str) and _LINK_RE.fullmatch(link) else None


def _channels(settings) -> list[dict]:
    chs = _g(settings, "channels", default=[])
    out = []
    for c in chs if isinstance(chs, list) else []:
        if isinstance(c, dict) and isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool):
            out.append(c)
    return out[:MAX_CHANNELS]


def denial(decision: str, settings=None) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """HTML text and keyboard for a non-ok access decision (Store.access): join buttons and
    ✅ I joined for need_member, 🙋 Ask for access for request, ✅ I agree for terms."""
    settings = _d(settings)
    if decision == "terms":
        return TERMS_HTML, _kb([[_btn("✅ I agree", gate_cb("ok"))]])
    if decision == "need_member":
        chs = _channels(settings)
        lines = [NEED_MEMBER_HTML] + [f"• <b>{e(clip(c.get('title') or 'a channel', 64))}</b>" for c in chs]
        rows = [[InlineKeyboardButton(text=ui._plain(f"📢 {ui._clean(c.get('title') or 'Join')}", 40),
                                      url=channel_link(c))] for c in chs if channel_link(c)]
        rows.append([_btn("✅ I joined", gate_cb("jn"))])
        lines.append("<i>Then tap ✅ I joined.</i>")
        return "\n".join(lines), _kb(rows)
    if decision == "request":
        return REQUEST_HTML, _kb([[_btn("🙋 Ask for access", gate_cb("rq"))]])
    if decision == "pending":
        return PENDING_HTML, None
    if decision == "maintenance":
        return f"🛠 <b>Maintenance</b>\n<i>{maint_html(settings)}</i>", None
    if decision == "banned":
        return BANNED_HTML, None
    return CLOSED_HTML, None


def denial_alert(decision: str, settings=None) -> str:
    """Plain alert (<= 200 characters) for a callback from a user with a non-ok decision."""
    if decision == "maintenance":
        t = _g(_d(settings), "maintenance", "text", default="")
        return _plain("🛠 " + (ui.plain_ml(t if isinstance(t, str) else "", 190) or MAINT_DEFAULT))
    return {
        "terms": "📜 Please accept the notice first: send /start.",
        "need_member": "📢 Join the channel first, then send /start.",
        "request": "🔒 This bot is private. Send /start to ask for access.",
        "pending": "⏳ Your request is still waiting.",
        "banned": "⛔ You can't use this bot.",
    }.get(decision, "🔒 This bot is private.")


def request_notice(uid: int, entry=None, now=None) -> tuple[str, InlineKeyboardMarkup]:
    """The message staff with the users permission get for a new access request."""
    ent = _d(entry)
    un = _username(ent)
    lines = ["🙋 <b>Access request</b>",
             f"{e(_name(ent))}" + (f" · @{e(un)}" if un else "") + f" · <code>{int(uid)}</code>",
             f"<i>First seen {e(_when(ent.get('first'), now))}</i>"]
    rows = [[_btn("✅ Approve", cb("ra", uid)), _btn("🚫 Deny", cb("rd", uid))],
            [_btn("⛔ Deny and ban", cb("rb", uid)), _btn("👤 Card", cb("uc", uid))]]
    return "\n".join(lines), _kb(rows)


def request_done(uid: int, entry, outcome: str, by_name=None) -> str:
    """The staff notice after it was answered (approved / denied / banned / gone), no keyboard."""
    word = {"approved": "✅ Approved", "denied": "🚫 Denied", "banned": "⛔ Denied and banned"}.get(
        outcome, "⌛ No longer waiting")
    by = f" by {e(clip(ui._clean(by_name), NAME_MAX))}" if isinstance(by_name, str) and by_name.strip() else ""
    return f"🙋 <b>Access request</b> · {e(_name(_d(entry)))} · <code>{int(uid)}</code>\n{word}{by}"


# ---------- views ----------

WARNINGS = {
    "settings_bad": "The settings file couldn't be read, so only the owners can use the bot. A copy "
                    "was kept as settings.json.bad. An owner can tap ✅ Accept current state.",
    "users_bad": "The users file couldn't be read, so only the owners can use the bot. A copy was "
                 "kept as users.json.bad. An owner can tap ✅ Accept current state.",
    "no_channel": "Membership is required but no channel is set — nobody who needs it can get in.",
    "not_admin": "The bot is not an admin in a channel, so membership can't be checked there.",
    "state_write": "A state file couldn't be saved — check the disk.",
}


_FILE_WARN = {access.SETTINGS_FILE: "settings_bad", access.USERS_FILE: "users_bad"}
_BAD_CODES = ("settings_bad", "users_bad")


def _has_bad(ctx: AdminCtx) -> bool:
    raw = ctx.warnings if isinstance(ctx.warnings, (list, tuple, set, frozenset)) else []
    return any(_FILE_WARN.get(w, w) in _BAD_CODES for w in raw if isinstance(w, str))


def _warnings(ctx: AdminCtx) -> list[str]:
    st = _settings(ctx)
    raw = ctx.warnings if isinstance(ctx.warnings, (list, tuple, set, frozenset)) else []
    codes = []
    for w in raw:
        w = _FILE_WARN.get(w, w) if isinstance(w, str) else None
        if w and w not in codes:
            codes.append(w)
    needs = _g(st, "access", "guests") == "members" or _g(st, "access", "users_need_membership") is True
    if needs and not _channels(st) and "no_channel" not in codes:
        codes.append("no_channel")
    cs = _d(ctx.channel_status)
    if any(v == "not_admin" for v in cs.values()) and "not_admin" not in codes:
        codes.append("not_admin")
    out = []
    for c in codes[:6]:
        out.append(f"⚠️ <i>{e(WARNINGS.get(c, 'Check the bot: ' + clip(c, 40)))}</i>")
        if c == "users_bad":
            out.append(f"<i>{e(salvage_text(ctx.salvaged))}</i>")
    return out


def salvage_text(salvaged, done: bool = False) -> str:
    """What accepting the state does (done: did) to roles and bans after a bad users file
    (Store.salvaged counts)."""
    d = _d(salvaged)
    roles, bans = max(_i(d.get("roles")), 0), max(_i(d.get("bans")), 0)
    if not roles and not bans:
        return ("Nothing could be recovered from the damaged users file: "
                + ("all roles and bans were reset." if done else "accepting resets all roles and bans."))
    return (f"{roles} role{'s' if roles != 1 else ''} and {bans} ban{'s' if bans != 1 else ''} "
            "recovered from the damaged users file; " + ("they were kept." if done else "accepting keeps them."))


def _notice(ctx: AdminCtx) -> list[str]:
    n = ctx.notice
    if isinstance(n, ui.Html):
        return [n]
    return [f"ℹ️ <i>{e(clip(n, 300))}</i>", ""] if isinstance(n, str) and n.strip() else []


def _home(ctx: AdminCtx):
    st, perms = _settings(ctx), _perms(ctx.perms)
    c = counts(ctx)
    guests = _g(st, "access", "guests", default="none")
    maint = _g(st, "maintenance", "on") is True
    today = _day(ctx, 0)
    lines = _notice(ctx) + [
        f"🎛 <b>Control panel</b> · {ROLE_EMOJI.get(ctx.role, '')} {e(ctx.role)}",
        "",
        f"Guests: <b>{e(GUEST_LABELS.get(guests, guests))}</b>"
        + (" · 🛠 <b>maintenance on</b>" if maint else ""),
        f"Users: {c['users']} · staff: {c['staff']} · banned: {c['banned']} · known: {c['known']}",
        f"Requests waiting: {c['pending']}",
        f"Queue now: {_i(ctx.queue_now)} · jobs today: {_i(today.get('jobs'))}",
    ]
    gl = _groups_line(ctx)
    if gl:
        lines.append(gl)
    w = _warnings(ctx)
    if w:
        lines += [""] + w
    rows, row = [], []
    for code, (label, perm) in SECTIONS.items():
        if perm not in perms:
            continue
        if code == "rq" and c["pending"]:
            label = f"{label} ({c['pending']})"
        row.append(_btn(label, cb("v", code)))
        if len(row) == 2:
            rows.append(row)
            row = []
    rows.append(row)
    if _has_bad(ctx) and "admins" in perms and ctx.role == access.OWNER:
        rows.append([_btn("✅ Accept current state", cb("wc"))])
    rows.append([_btn("✖ Close", cb("x"))])
    return "\n".join(lines), _kb(rows)


GUEST_LABELS = {"none": "nobody (private)", "members": "channel members", "request": "on request",
                "open": "everyone"}
_GUEST_HELP = {
    "none": "only users you add (and staff) can use the bot",
    "members": "anyone who is a member of your channels",
    "request": "guests can ask; staff approve or deny",
    "open": "anyone who finds the bot",
}


def _back(to: str = "h"):
    return [_btn("⬅️ Back", cb("h") if to == "h" else cb("v", to))]


def _radio(on: bool, label: str) -> str:
    return f"{'🔘' if on else '⚪'} {label}"


def _access(ctx: AdminCtx):
    a = _d(_settings(ctx).get("access"))
    guests = a.get("guests", "none")
    um = a.get("users_need_membership") is True
    rule = a.get("membership_rule", "any")
    deny = a.get("deny_reply", "silent")
    terms = a.get("terms", True) is not False
    lines = _notice(ctx) + ["🔐 <b>Access</b>", "", "<b>Who can use the bot</b>"]
    lines += [f"{'🔘' if guests == v else '⚪'} <b>{e(GUEST_LABELS[v])}</b> — <i>{e(_GUEST_HELP[v])}</i>"
              for v in GUEST_CODES.values()]
    lines += ["",
              f"Users must also be channel members: <b>{'yes' if um else 'no'}</b>",
              f"Membership rule: <b>{'any one channel' if rule == 'any' else 'every channel'}</b>",
              f"Refused people get: <b>{'nothing (silent)' if deny == 'silent' else 'a short message'}</b>",
              f"Rights notice for non-staff: <b>{'on' if terms else 'off'}</b>"]
    rows = [[_btn(_radio(guests == v, GUEST_LABELS[v].split(' (')[0].capitalize()), cb("gm", k))]
            for k, v in GUEST_CODES.items()]
    rows += [[_btn(f"{'✅' if um else '▫️'} Users need membership", cb("um", 0 if um else 1))],
             [_btn(_radio(rule == "any", "Any channel"), cb("mr", "any")),
              _btn(_radio(rule == "all", "All channels"), cb("mr", "all"))],
             [_btn(_radio(deny == "silent", "Silent"), cb("dr", "s")),
              _btn(_radio(deny == "message", "Message"), cb("dr", "m"))],
             [_btn(f"{'✅' if terms else '▫️'} Rights notice", cb("tm", 0 if terms else 1))],
             _back()]
    return "\n".join(lines), _kb(rows)


_CH_STATUS = {"ok": "✅ bot is admin", "not_admin": "⚠️ bot is not an admin", "error": "❓ couldn't check"}


def _channels_view(ctx: AdminCtx):
    chs = _channels(_settings(ctx))
    cs = _d(ctx.channel_status)
    lines = _notice(ctx) + [f"📢 <b>Channels</b> ({len(chs)} of {MAX_CHANNELS})", ""]
    rows = []
    if chs:
        for i, c in enumerate(chs, 1):
            link = channel_link(c)
            status = _CH_STATUS.get(cs.get(c["id"]), "· not checked yet")
            lines.append(f"{i}. <b>{e(clip(c.get('title') or 'channel', 64))}</b> <code>{int(c['id'])}</code>")
            lines.append(f"   {e(status)}" + (f" · {e(link)}" if link else " · <i>no invite link</i>"))
            rows.append([_btn(f"✖ {ui._clean(c.get('title') or 'channel')}", cb("cx", c["id"]))])
    else:
        lines.append("<i>No channels yet. Add one to use membership checks.</i>")
    lines += ["", "<i>The bot must be an admin in each channel to see who is a member.</i>"]
    tail = []
    if len(chs) < MAX_CHANNELS:
        tail.append(_btn("➕ Add", cb("ca")))
    if chs:
        tail.append(_btn("🔄 Re-check", cb("cr")))
    rows += [tail, _back()]
    return "\n".join(lines), _kb(rows)


AUD_LABELS = {"everyone": "everyone", "users": "users & staff", "staff": "staff only", "owners": "owners only"}
AUD_EMOJI = {"everyone": "🌍", "users": "👤", "staff": "🧰", "owners": "👑"}


next_audience = access.next_audience


def _features(ctx: AdminCtx):
    f = _d(_settings(ctx).get("features"))
    lines = _notice(ctx) + ["🧩 <b>Features</b>", "<i>Tap one to change who can use it "
                            "(everyone → users → staff → owners). Owners always have every feature.</i>", ""]
    rows = []
    code_of = {v: k for k, v in AUD_CODES.items()}
    for code in access.FEATURES:
        aud = f.get(code) if f.get(code) in AUD_CYCLE else "everyone"
        label = ui.feature_label(code)
        lines.append(f"{AUD_EMOJI[aud]} <b>{e(label)}</b> — {e(AUD_LABELS[aud])}")
        nxt = next_audience(aud)
        rows.append([_btn(f"{label}: {AUD_LABELS[aud]}", cb("fc", code, code_of[nxt]))])
    rows.append(_back())
    return "\n".join(lines), _kb(rows)


def _hard(h) -> access.Hard:
    return h if isinstance(h, access.Hard) else access.Hard(upload_mb=1536, max_files=20, max_queue=3)


def limit_bounds(key: str, hard=None) -> tuple[int, int]:
    """(min, max) of a LIMIT_KEYS code, from access.limit_bounds and the env hard limits."""
    tier, fld = LIMIT_KEYS[key]
    return access.limit_bounds("queue" if tier == "queue" else fld, _hard(hard))


def limit_value(settings, key: str) -> Optional[int]:
    tier, fld = LIMIT_KEYS[key]
    v = _g(settings, "limits", "queue") if tier == "queue" else _g(settings, "limits", tier, fld)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def limit_step(key: str, value: int) -> int:
    fld = LIMIT_KEYS[key][1]
    if fld == "upload_mb":
        return 256 if value >= 1024 else 128 if value >= 256 else 32
    return 5 if fld == "daily_jobs" and value >= 20 else 1


def parse_limit(key: str, text, hard=None) -> Optional[int]:
    """A typed number for limit key, within limit_bounds; None when it is not a number or out of range.
    Upload accepts '1.5 GB' / '800 MB' / '800'."""
    if key not in LIMIT_KEYS or not isinstance(text, str):
        return None
    t = text.strip().lower().replace(",", ".")
    m = re.fullmatch(r"(\d{1,7}(?:\.\d{1,2})?)\s*(gb|mb)?", t)
    if not m:
        return None
    num, unit = float(m.group(1)), m.group(2)
    if LIMIT_KEYS[key][1] == "upload_mb":
        v = int(num * 1024) if unit == "gb" else int(num)
    elif unit or num != int(num):
        return None
    else:
        v = int(num)
    lo, hi = limit_bounds(key, hard)
    return v if lo <= v <= hi else None


def _fmt_limit(key: str, v: Optional[int]) -> str:
    if v is None:
        return "?"
    fld = LIMIT_KEYS[key][1]
    if fld == "upload_mb":
        return ui._mb_or_gb(v)
    if fld == "daily_jobs" and v == 0:
        return "no limit"
    return str(v)


def _limits(ctx: AdminCtx):
    st, env = _settings(ctx), ctx.hard
    lines = _notice(ctx) + ["📏 <b>Limits</b>",
                            f"<i>The server's own limits are the ceiling: "
                            f"{e(ui._mb_or_gb(limit_bounds('uup', env)[1]))} per file, "
                            f"{limit_bounds('uad', env)[1]} add-ons, queue {limit_bounds('q', env)[1]}. "
                            "Staff always get those, with no daily limit.</i>"]
    rows = []
    for tier, title in (("u", "👤 Users"), ("g", "👋 Guests")):
        lines += ["", f"<b>{title}</b>"]
        for fcode, fld in (("up", "upload_mb"), ("dj", "daily_jobs"), ("sg", "staging"), ("ad", "addons")):
            key = tier + fcode
            v = limit_value(st, key)
            label, unit = LIMIT_FIELDS[fld]
            lines.append(f"{e(label)}: <b>{e(_fmt_limit(key, v))}</b>")
            rows.append(_limit_row(key, v, env, f"{title.split()[0]} {label}"))
    v = limit_value(st, "q")
    lines += ["", f"<b>🚦 Queue</b> (users and guests together): <b>{e(_fmt_limit('q', v))}</b> jobs"]
    rows.append(_limit_row("q", v, env, "🚦 Queue"))
    lines += ["", "<i>Tap − / + to change, or the middle button to type a number.</i>"]
    rows.append(_back())
    return "\n".join(lines), _kb(rows)


def _limit_row(key: str, v: Optional[int], env, label: str) -> list:
    lo, hi = limit_bounds(key, env)
    cur = min(max(v if v is not None else lo, lo), hi)
    step = limit_step(key, cur)
    down = max(lo, cur - limit_step(key, max(cur - 1, lo)))
    up = min(hi, cur + step)
    row = []
    row.append(_btn("−", cb("lm", key, down)) if down != cur else _btn("·", cb("lp", key)))
    row.append(_btn(f"{label}: {_fmt_limit(key, cur)}", cb("lp", key)))
    row.append(_btn("+", cb("lm", key, up)) if up != cur else _btn("·", cb("lp", key)))
    return row


def _user_line(ctx: AdminCtx, uid: int, ent: dict) -> str:
    r = role_of(ctx, uid)
    mark = "⛔" if ent.get("banned") is True and r != "owner" else ROLE_EMOJI.get(r, "")
    un = _username(ent)
    return (f"{mark} {e(_name(ent))}" + (f" · @{e(un)}" if un else "")
            + f" · <code>{uid}</code> · <i>{e(_ago(ctx.now - (_n(ent.get('last')) or 0)) if _n(ent.get('last')) else 'never')}</i>")


def _users(ctx: AdminCtx):
    tab = ctx.tab if ctx.tab in TABS else "s"
    all_rows = tab_rows(ctx, tab)
    pages = max((len(all_rows) + PAGE - 1) // PAGE, 1)
    page = min(max(_i(ctx.page), 0), pages - 1)
    chunk = all_rows[page * PAGE:(page + 1) * PAGE]
    head = f"👥 <b>Users</b> · {e(TABS[tab])} ({len(all_rows)})" + (f" · page {page + 1} of {pages}" if pages > 1 else "")
    body = [_user_line(ctx, uid, ent) for uid, ent in chunk] or ["<i>Nobody here.</i>"]
    body = fit_lines(body, TARGET_TEXT - 600)
    lines = _notice(ctx) + [head, ""] + body
    short = {"s": "Staff", "u": "Users", "b": "Banned", "r": "Requests", "g": "Guests"}
    tabs = [_btn(("• " if t == tab else "") + short[t], cb("ul", t, 0)) for t in TABS]
    rows = [tabs[:3], tabs[3:]]
    for uid, ent in chunk:
        r = role_of(ctx, uid)
        rows.append([_btn(f"{ROLE_EMOJI.get(r, '')} {_name(ent, 24)} · {uid}", cb("uc", uid))])
    nav = []
    if page > 0:
        nav.append(_btn("◀️", cb("ul", tab, page - 1)))
    if page < pages - 1:
        nav.append(_btn("▶️", cb("ul", tab, page + 1)))
    rows += [nav, [_btn("🔎 Find", cb("uf")), _btn("➕ Add user", cb("ua"))], _back()]
    return "\n".join(lines), _kb(rows)


def _requests(ctx: AdminCtx):
    rs = tab_rows(ctx, "r")
    pages = max((len(rs) + PAGE - 1) // PAGE, 1)
    page = min(max(_i(ctx.page), 0), pages - 1)
    chunk = rs[page * PAGE:(page + 1) * PAGE]
    lines = _notice(ctx) + [f"🙋 <b>Requests</b> ({len(rs)})" + (f" · page {page + 1} of {pages}" if pages > 1 else ""), ""]
    if _g(_settings(ctx), "access", "guests") != "request":
        lines += ["<i>Guests can't ask right now: set Access → On request to take new ones.</i>", ""]
    body = [f"{e(_name(ent))}" + (f" · @{e(_username(ent))}" if _username(ent) else "")
            + f" · <code>{uid}</code> · <i>{e(_ago(ctx.now - (_n(ent.get('req')) or ctx.now)))}</i>"
            for uid, ent in chunk] or ["<i>No requests waiting.</i>"]
    lines += fit_lines(body, TARGET_TEXT - 600)
    rows = []
    for uid, ent in chunk:
        rows.append([_btn(f"✅ {_name(ent, 16)}", cb("ra", uid)), _btn("🚫", cb("rd", uid)),
                     _btn("⛔", cb("rb", uid)), _btn("👤", cb("uc", uid))])
    nav = []
    if page > 0:
        nav.append(_btn("◀️", cb("rl", page - 1)))
    if page < pages - 1:
        nav.append(_btn("▶️", cb("rl", page + 1)))
    rows += [nav, _back()]
    if chunk:
        lines += ["", "<i>✅ approve · 🚫 deny · ⛔ deny and ban</i>"]
    return "\n".join(lines), _kb(rows)


def card_buttons(ctx: AdminCtx, uid: int) -> list[list[InlineKeyboardButton]]:
    """The user card's action rows the actor may use (cosmetic; access.set_role decides)."""
    perms, rows = _perms(ctx.perms), []
    if not _can_act(ctx, uid):
        return rows
    r, ent = role_of(ctx, uid), _entry(ctx, uid)
    banned = ent.get("banned") is True
    remove_perm = {"admin": "admins", "manager": "managers"}.get(r, "users")
    roles = []
    if "users" in perms and r != "user" and not banned:
        roles.append(_btn("👤 Make user", cb("ur", uid, "u")))
    if "managers" in perms and r != "manager" and not banned and ROLE_RANK[ctx.role] > ROLE_RANK["manager"]:
        roles.append(_btn("🧰 Make manager", cb("ur", uid, "m")))
    if "admins" in perms and r != "admin" and not banned and ROLE_RANK[ctx.role] > ROLE_RANK["admin"]:
        roles.append(_btn("🛡 Make admin", cb("ur", uid, "a")))
    if roles and r in ("manager", "admin") and remove_perm not in perms:
        roles = []  # can't take their current role away, so can't change it either
    rows.append(roles)
    act = []
    if r != GUEST and remove_perm in perms:
        act.append(_btn("✖ Remove role", cb("ur", uid, "n")))
    if remove_perm in perms and "users" in perms:
        act.append(_btn("✅ Unban" if banned else "⛔ Ban", cb("ub", uid, 0 if banned else 1)))
    rows.append(act)
    if "users" in perms and _i(ent.get("today")) > 0:
        rows.append([_btn("🔄 Reset today's jobs", cb("uz", uid))])
    if "users" in perms and _n(ent.get("req")) and r == GUEST and not banned:
        rows.append([_btn("✅ Approve request", cb("ra", uid)), _btn("🚫 Deny", cb("rd", uid))])
    return rows


def _card(ctx: AdminCtx):
    uid = ctx.target
    if not _uid_ok(uid):
        return "👤 <b>User</b>\n\n<i>No such user.</i>", _kb([[card_back(ctx)]])
    ent = _entry(ctx, uid)
    r = role_of(ctx, uid)
    known = bool(ent) or r == "owner"
    un = _username(ent)
    lines = _notice(ctx) + [f"{ROLE_EMOJI.get(r, '')} <b>{e(_name(ent))}</b>" + (f" · @{e(un)}" if un else ""),
                            f"ID: <code>{uid}</code>",
                            f"Role: <b>{e(r)}</b>" + (" · <i>set in the server config</i>" if r == "owner" else "")]
    if not known:
        lines.append("<i>Not seen by the bot yet.</i>")
    if ent.get("banned") is True and r != "owner":
        lines.append("⛔ <b>Banned</b>")
    if _n(ent.get("req")):
        lines.append(f"🙋 Asked for access {e(_ago(ctx.now - _n(ent.get('req'))))}")
    if ent.get("blocked") is True:
        lines.append("🔕 <i>Has blocked the bot</i>")
    if r not in STAFF:
        lines.append(f"Rights notice: {'accepted' if ent.get('terms') is True else 'not yet'}")
    lines += [f"First seen: {e(_when(ent.get('first')))}",
              f"Last seen: {e(_when(ent.get('last'), ctx.now))}",
              f"Jobs today: {_i(ent.get('today')) if ent.get('day') == _today(ctx) else 0} · total: {_i(ent.get('total'))}"]
    rows = card_buttons(ctx, uid)
    if uid == ctx.actor:
        lines.append("<i>This is you.</i>")
    rows.append([card_back(ctx)])
    return "\n".join(lines), _kb(rows)


def card_back(ctx: AdminCtx) -> InlineKeyboardButton:
    """The card's Back: to the Requests page it came from, else to the Users tab and page."""
    page = max(_i(ctx.page), 0)
    if ctx.came_from == "rq":
        return _btn("⬅️ Back", cb("rl", page))
    return _btn("⬅️ Back", cb("ul", ctx.tab if ctx.tab in TABS else "s", page))


def _maintenance(ctx: AdminCtx):
    m = _d(_settings(ctx).get("maintenance"))
    on = m.get("on") is True
    lines = _notice(ctx) + ["🛠 <b>Maintenance</b>", "",
                            f"Now: <b>{'on' if on else 'off'}</b>",
                            "<i>When on, users and guests can't upload or start jobs; running jobs finish. "
                            "Staff are never blocked.</i>", "",
                            f"Text: <i>{maint_html(_settings(ctx))}</i>"]
    rows = [[_btn("🟢 Turn off" if on else "🛠 Turn on", cb("mo", 0 if on else 1))],
            [_btn("✏️ Set text", cb("mp"))], _back()]
    return "\n".join(lines), _kb(rows)


def _today(ctx: AdminCtx) -> str:
    v = _n(ctx.now) or 0
    return time.strftime("%Y-%m-%d", time.gmtime(max(v, 0)))


def _day(ctx: AdminCtx, back: int) -> dict:
    v = (_n(ctx.now) or 0) - back * DAY
    key = time.strftime("%Y-%m-%d", time.gmtime(max(v, 0)))
    st = _d(ctx.stats)
    return _d(_d(st.get("days")).get(key) if "days" in st else st.get(key))


_STATE_ICON = {"staging": "📝", "queued": "⏳", "running": "🛠", "cancelling": "🛑", "uploading": "📤"}


def job_cancel_ok(ctx: AdminCtx, job) -> bool:
    """Whether the actor may cancel this job (cancel_any; managers not staff jobs)."""
    if "cancel_any" not in _perms(ctx.perms) or not isinstance(job, dict):
        return False
    return not (ctx.role == "manager" and job.get("staff") is True)


def _jobs(ctx: AdminCtx) -> list[dict]:
    js = ctx.jobs if isinstance(ctx.jobs, list) else []
    return [j for j in js if isinstance(j, dict) and isinstance(j.get("tag"), str)
            and re.fullmatch(_TAG, j["tag"])][:12]


def _stats(ctx: AdminCtx):
    t = _day(ctx, 0)
    week = {"jobs": 0, "ok": 0, "failed": 0, "cancelled": 0}
    for i in range(7):
        d = _day(ctx, i)
        for k in week:
            week[k] += _i(d.get(k))
    c = counts(ctx)
    lines = _notice(ctx) + ["📊 <b>Stats &amp; queue</b>", "",
                            f"<b>Today</b>: {_i(t.get('jobs'))} jobs · ✅ {_i(t.get('ok'))} · ❌ {_i(t.get('failed'))}"
                            f" · 🛑 {_i(t.get('cancelled'))} · {_i(t.get('users'))} people",
                            f"<b>7 days</b>: {week['jobs']} jobs · ✅ {week['ok']} · ❌ {week['failed']}"
                            f" · 🛑 {week['cancelled']}"]
    reasons = _d(t.get("reasons"))
    rs = sorted(((k, _i(v)) for k, v in reasons.items() if isinstance(k, str) and _i(v) > 0),
                key=lambda x: -x[1])[:6]
    if rs:
        lines.append("<i>Failures today: " + e(", ".join(f"{clip(k, 20)} {v}" for k, v in rs)) + "</i>")
    lines.append(f"<b>People</b>: 👑🛡🧰 {c['staff']} staff · 👤 {c['users']} users · 👋 {c['guests']} guests"
                 f" · ⛔ {c['banned']} banned")
    free = _n(ctx.disk_free_gb)
    if free is not None:
        lines.append(f"<b>Disk free</b>: {free:.1f} GB")
    js = _jobs(ctx)
    lines += ["", f"<b>Active jobs</b> ({len(js)})"]
    rows = []
    if js:
        body = []
        for j in js:
            uid = j.get("uid")
            who = _name(_entry(ctx, uid), 20) if _uid_ok(uid) else "?"
            state = j.get("state") if isinstance(j.get("state"), str) else "?"
            body.append(f"{_STATE_ICON.get(state, '•')} {e(clip(state, 12))} · {e(who)}"
                        + (f" <code>{uid}</code>" if _uid_ok(uid) else "")
                        + (" · <i>staff</i>" if j.get("staff") is True else "")
                        + (" · 👪" if j.get("group") is True else "")
                        + f" · {e(_sz(j.get('size')))} · {e(ui._dur(j.get('age')))}")
            if job_cancel_ok(ctx, j) and state in ("staging", "queued", "running"):
                rows.append([_btn(f"✖ Cancel {who} · {j['tag']}", cb("jc", j["tag"]))])
        lines += fit_lines(body, TARGET_TEXT - 1200)
    else:
        lines.append("<i>Nothing running.</i>")
    rows += [[_btn("🔄 Refresh", cb("v", "st"))], _back()]
    return "\n".join(lines), _kb(rows)


def job_cancel_confirm(ctx: AdminCtx, tag: str):
    """'Cancel this job?' for the job with this tag (gone: says so)."""
    j = next((x for x in _jobs(ctx) if x["tag"] == tag), None)
    if j is None:
        return "✖ <b>Cancel a job</b>\n\n<i>That job is no longer active.</i>", _kb([[_btn("⬅️ Back", cb("v", "st"))]])
    uid = j.get("uid")
    who = _name(_entry(ctx, uid), 32) if _uid_ok(uid) else "?"
    text = (f"✖ <b>Cancel this job?</b>\n\n{e(who)}" + (f" <code>{uid}</code>" if _uid_ok(uid) else "")
            + f" · {e(clip(str(j.get('state') or '?'), 12))} · {e(_sz(j.get('size')))}\n"
            "<i>Its files are deleted and its owner is told it was cancelled.</i>")
    return text, _kb([[_btn("✖ Yes, cancel it", cb("jk", tag)), _btn("⬅️ Keep", cb("v", "st"))]])


def clean_broadcast(text) -> Optional[str]:
    """Broadcast text as it will be sent (plain, no parse mode): control and bidi characters dropped
    except newlines, at most BROADCAST_MAX characters; None when nothing is left or it is longer."""
    if not isinstance(text, str):
        return None
    lines = [ui._clean(x).rstrip() for x in text.replace("\r\n", "\n").split("\n")]
    out = "\n".join(lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out if 1 <= len(out) <= BROADCAST_MAX else None


def _broadcast(ctx: AdminCtx):
    """ctx.broadcast: {text: draft (plain) | None, audience: e/u/s, counts: {e,u,s: recipients},
    running: bool, sent, failed, blocked, total, done: bool, stopped: bool}."""
    b = _d(ctx.broadcast)
    aud = b.get("audience") if b.get("audience") in BC_AUD else "u"
    cnt = _d(b.get("counts"))
    lines = _notice(ctx) + ["📣 <b>Broadcast</b>", ""]
    rows = []
    if b.get("running") is True or b.get("done") is True:
        total = _i(b.get("total"))
        done = _i(b.get("sent")) + _i(b.get("failed")) + _i(b.get("blocked"))
        pct = done * 100 // total if total else 100
        state = ("⏹ <b>Stopped</b>" if b.get("stopped") is True else "✅ <b>Finished</b>") if b.get("done") is True \
            else "📤 <b>Sending…</b>"
        lines += [state, ui.bar(min(pct, 100)),
                  f"Sent {_i(b.get('sent'))} of {total} · failed {_i(b.get('failed'))} · "
                  f"blocked the bot {_i(b.get('blocked'))}"]
        if b.get("running") is True:
            rows.append([_btn("⏹ Stop", cb("bx"))])
        else:
            rows.append([_btn("✏️ New message", cb("bp"))])
    else:
        draft = clean_broadcast(b.get("text")) if b.get("text") is not None else None
        if draft:
            lines += ["<b>Preview</b> (sent as plain text):", f"<blockquote>{ui.esc_ml(draft, 2600, max_lines=60)}</blockquote>", "",
                      "<b>Send to</b>:"]
            for k, label in (("e", "everyone the bot knows"), ("u", "users and staff"), ("s", "staff only")):
                n = cnt.get(k)
                lines.append(f"{'🔘' if aud == k else '⚪'} {label}" + (f" — {_i(n)}" if isinstance(n, int) else ""))
            lines.append("<i>Never to banned people, or anyone not seen for 180 days.</i>")
            rows += [[_btn(_radio(aud == k, w), cb("ba", k)) for k, w in (("e", "All"), ("u", "Users"), ("s", "Staff"))],
                     [_btn("📣 Send…", cb("bq"))],
                     [_btn("✏️ Edit text", cb("bp")), _btn("🗑 Discard", cb("bd"))]]
        else:
            lines.append("<i>Write a message to everyone, to users and staff, or to staff only. "
                         "You'll see a preview before anything is sent.</i>")
            rows.append([_btn("✏️ Write message", cb("bp"))])
    rows.append(_back())
    return "\n".join(lines), _kb(rows)


def broadcast_confirm(ctx: AdminCtx):
    """'Send to N people?' for the current draft."""
    b = _d(ctx.broadcast)
    aud = b.get("audience") if b.get("audience") in BC_AUD else "u"
    n = _d(b.get("counts")).get(aud)
    who = {"e": "everyone the bot knows", "u": "users and staff", "s": "staff only"}[aud]
    text = (f"📣 <b>Send this message?</b>\n\nTo: <b>{who}</b>"
            + (f" — {_i(n)} people" if isinstance(n, int) else "") + "\n<i>This can't be undone.</i>")
    return text, _kb([[_btn("📣 Yes, send", cb("bs")), _btn("⬅️ Back", cb("v", "bc"))]])


AUDIT_ACTS = {
    "role": "set the role of", "ban": "banned", "unban": "unbanned", "reset_today": "reset today's jobs of",
    "approve": "approved", "deny": "denied", "deny_ban": "denied and banned", "set": "set",
    "channel_add": "added a channel", "channel_remove": "removed a channel", "clear_bad": "accepted the state",
    "broadcast": "broadcast", "cancel": "cancelled a job of", "add_user": "added",
    "group_allow": "allowed a group", "group_remove": "removed a group", "group_set": "changed a group",
    "group_pending": "noted a new group", "group_ignore": "ignored a group", "group_migrate": "moved a group",
    "group_state": "updated a group",
}


def _audit(ctx: AdminCtx):
    es = [x for x in (ctx.audit if isinstance(ctx.audit, list) else []) if isinstance(x, dict)][-20:]
    lines = _notice(ctx) + [f"📜 <b>Audit</b> (last {len(es)})", ""]
    body = []
    for x in reversed(es):
        by = x.get("by")
        who = _name(_entry(ctx, by), 20) if _uid_ok(by) else ("the bot" if by == 0 and not isinstance(by, bool) else "?")
        act = x.get("act") if isinstance(x.get("act"), str) else "?"
        tgt = x.get("target")
        det = x.get("detail")
        line = (f"<i>{e(_when(x.get('t'))[5:16])}</i> {e(who)}"
                + (f" <code>{by}</code>" if _uid_ok(by) else "")
                + f" · {e(AUDIT_ACTS.get(act, clip(act, 24)))}")
        if _uid_ok(tgt):
            line += f" → {e(_name(_entry(ctx, tgt), 20))} <code>{tgt}</code>"
        if isinstance(det, (str, int)) and not isinstance(det, bool) and str(det).strip():
            line += f" · <i>{e(clip(str(det), 120))}</i>"
        body.append(line)
    lines += fit_lines(body, TARGET_TEXT - 300) or ["<i>Nothing yet.</i>"]
    return "\n".join(lines), _kb([[_btn("🔄 Refresh", cb("v", "au"))], _back()])


def _texts(ctx: AdminCtx):
    t = _g(_settings(ctx), "texts", "welcome_extra", default="")
    t = ui.esc_ml(t if isinstance(t, str) else "", 2000)
    lines = _notice(ctx) + ["✏️ <b>Texts</b>", "",
                            "<b>Welcome line</b> — shown under the /start text:",
                            f"<blockquote>{t}</blockquote>" if t else "<i>none</i>"]
    rows = [[_btn("✏️ Set", cb("tp"))] + ([_btn("🗑 Clear", cb("tc"))] if t else []), _back()]
    return "\n".join(lines), _kb(rows)


_PROMPT_COPY = {
    "ch": ("📢 Add a channel", "Forward any post from the channel here, or send its @username or id "
           "(like -1001234567890). Add the bot to the channel as an admin first.", "ch"),
    "uf": ("🔎 Find a user", "Send their id or @username (people the bot has seen).", "us"),
    "ua": ("➕ Add a user", "Send their id, or forward a message from them. They get the user role.", "us"),
    "mt": ("🛠 Maintenance text", "Send the text people see during maintenance (up to 300 characters).", "mt"),
    "bc": ("📣 Broadcast", f"Send the message (plain text, up to {BROADCAST_MAX} characters). You'll see "
           "a preview first.", "bc"),
    "tw": ("✏️ Welcome line", f"Send the line shown under the /start text (up to {ui.WELCOME_EXTRA_MAX} "
           "characters, plain text).", "tx"),
}


def prompt(code: str, ctx: Optional[AdminCtx] = None, error=None):
    """A prompt view: what to send, an error line from the last try, ✖ Cancel. code in PROMPTS."""
    ctx = ctx or AdminCtx()
    if code.startswith("l") and code[1:] in LIMIT_KEYS:
        key = code[1:]
        tier, fld = LIMIT_KEYS[key]
        lo, hi = limit_bounds(key, ctx.hard)
        what = "Queue" if tier == "queue" else f"{'Users' if tier == 'user' else 'Guests'}: {LIMIT_FIELDS[fld][0]}"
        how = (f"Send a number from {lo} to {hi}" + (" (MB, or like 1.5 GB)" if fld == "upload_mb" else "")
               + (" — 0 means no limit" if fld == "daily_jobs" else "") + ".")
        title, back = f"📏 {what}", "lm"
        now = _fmt_limit(key, limit_value(_settings(ctx), key))
        lines = [f"<b>{e(title)}</b>", f"Now: <b>{e(now)}</b>"]
    elif code in _PROMPT_COPY:
        title, how, back = _PROMPT_COPY[code]
        lines = [f"<b>{e(title)}</b>"]
    else:
        return "<i>Nothing to answer.</i>", _kb([_back()])
    if error:
        lines.append(f"⚠️ <i>{e(clip(str(error), 200))}</i>")
    lines += ["", e(how), "<i>/cancel to stop.</i>"]
    return "\n".join(lines), _kb([[_btn("✖ Cancel", cb("pc")), _btn("⬅️ Back", cb("v", back) if back else cb("h"))]])


# ---------- groups ----------

GROUP_RULE_LABELS = {"members": "everyone in the group", "roles": "users and staff only"}
GROUP_DELIVER_LABELS = {"private": "in private", "group": "in the group"}
GROUP_HOWTO = ("<b>How to add a group</b>\n"
               "1. Turn on <b>Groups</b> here.\n"
               "2. In Telegram, add the bot to the group (you, as an owner or admin of the bot).\n"
               "3. Tap ✅ Allow on the message the bot sends you, or below.\n"
               "4. For the bot to see files that aren't replies to it, either make it an admin of "
               "the group, or turn off its privacy mode in BotFather (/setprivacy → Disable) and "
               "add it again. That step is the bot owner's.\n"
               "<i>⚠️ marks a group where the bot only sees replies and commands.</i>")


def _group_list(settings) -> list[dict]:
    lst = _g(_d(settings), "groups", "list", default=[])
    return [x for x in (lst if isinstance(lst, list) else [])
            if isinstance(x, dict) and access.valid_group_id(x.get("id"))][:access.MAX_GROUPS]


def _pending_list(settings) -> list[dict]:
    lst = _g(_d(settings), "groups", "pending", default=[])
    return [x for x in (lst if isinstance(lst, list) else [])
            if isinstance(x, dict) and access.valid_group_id(x.get("id"))][:access.MAX_PENDING_GROUPS]


def _gtitle(g, n: int = 64) -> str:
    """Raw group title (untrusted; escape at render time), or its id."""
    t = g.get("title") if isinstance(g, dict) else None
    t = " ".join(ui._clean(t).split()) if isinstance(t, str) else ""
    return ui._plain(t, n) if t else str(g.get("id") if isinstance(g, dict) else "group")


def _read_mark(g) -> str:
    v = g.get("can_read")
    return "✓ sees all messages" if v is True else "⚠️ sees replies only" if v is False else "❔ not checked yet"


def _groups_line(ctx: AdminCtx) -> str:
    st = _settings(ctx)
    on = _g(st, "groups", "enabled") is True
    pend = len(_pending_list(st))
    if not on and not pend:
        return ""
    return (f"Groups: <b>{'on' if on else 'off'}</b> · {len(_group_list(st))} allowed"
            + (f" · {pend} waiting" if pend else ""))


def _group_status(g) -> str:
    out = []
    if g.get("gone") is True:
        out.append("🚪 bot was removed")
    if g.get("paused") is True:
        out.append("⏸ paused")
    return " · ".join(out)


def _groups_view(ctx: AdminCtx):
    st = _settings(ctx)
    on = _g(st, "groups", "enabled") is True
    leave = _g(st, "groups", "leave_unknown", default=True) is not False
    gs, pend = _group_list(st), _pending_list(st)
    lines = _notice(ctx) + [f"👪 <b>Groups</b> ({len(gs)} of {access.MAX_GROUPS})", "",
                            f"Bot in groups: <b>{'on' if on else 'off'}</b>"
                            + ("" if on else " — <i>every group is ignored</i>"),
                            f"Leave groups added by others: <b>{'yes' if leave else 'no'}</b>", ""]
    body = []
    for i, g in enumerate(gs, 1):
        rule, dl = g.get("rule"), g.get("deliver")
        status = _group_status(g)
        body.append(f"{i}. <b>{e(clip(_gtitle(g), 64))}</b> <code>{int(g['id'])}</code>\n"
                    f"   {e(GROUP_RULE_LABELS.get(rule, 'users and staff only'))} · apps "
                    f"{e(GROUP_DELIVER_LABELS.get(dl, 'in private'))} · {e(_read_mark(g))}"
                    + (f" · {e(status)}" if status else ""))
    if not body:
        body = ["<i>No groups allowed yet.</i>"]
    pbody = []
    if pend:
        pbody = ["", f"<b>Waiting for you</b> ({len(pend)})"] + [
            f"• {e(clip(_gtitle(p), 64))} <code>{int(p['id'])}</code>" for p in pend]
    tail = ["", f"<blockquote expandable>{GROUP_HOWTO}</blockquote>"]
    fixed = ulen("\n".join(lines + pbody + tail))
    lines += fit_lines(body, TARGET_TEXT - fixed - 2) + pbody + tail
    rows = [[_btn(f"{'✅' if on else '▫️'} Bot in groups", cb("ge", 0 if on else 1))],
            [_btn(f"{'✅' if leave else '▫️'} Leave groups added by others", cb("gl", 0 if leave else 1))]]
    for g in gs:
        cr = g.get("can_read")
        mark = "⏸ " if g.get("paused") is True else "" if cr is True else "⚠️ " if cr is False else "❔ "
        rows.append([_btn(f"{mark}⚙️ {_gtitle(g, 40)}", cb("gc", g["id"]))])
    for p in pend:
        rows.append([_btn(f"✅ Allow {_gtitle(p, 30)}", cb("ga", p["id"])), _btn("🚫 Ignore", cb("gi", p["id"]))])
    rows.append(_back())
    return "\n".join(lines), _kb(rows)


def _find_group(ctx: AdminCtx, gid) -> Optional[dict]:
    return next((g for g in _group_list(_settings(ctx)) if g["id"] == gid), None)


def _group_card(ctx: AdminCtx):
    g = _find_group(ctx, ctx.group)
    if g is None:
        return "👪 <b>Group</b>\n\n<i>That group is no longer allowed.</i>", _kb([_back("gr")])
    gid, rule, dl = g["id"], g.get("rule"), g.get("deliver")
    paused = g.get("paused") is True
    status = _group_status(g)
    lines = _notice(ctx) + [f"👪 <b>{e(clip(_gtitle(g), 64))}</b>", f"ID: <code>{int(gid)}</code>",
                            f"Who can use the bot here: <b>{e(GROUP_RULE_LABELS.get(rule, 'users and staff only'))}</b>",
                            "<i>Everyone: anyone in the group, with guest limits unless they have a role. "
                            "Banned people never.</i>",
                            f"Patched apps are sent: <b>{e(GROUP_DELIVER_LABELS.get(dl, 'in private'))}</b>",
                            f"Reading: {e(_read_mark(g))}"]
    if status:
        lines.append(f"Status: <b>{e(status)}</b>")
    if g.get("can_read") is False:
        lines += ["", "⚠️ <i>The bot only sees replies to it and commands here. Make it a group admin, "
                  "or turn off its privacy mode in BotFather (/setprivacy).</i>"]
    elif g.get("can_read") is not True:
        lines += ["", "❔ <i>Privacy mode unknown: the bot may only see replies to it and commands here. "
                  "To be sure, make it a group admin, or turn off its privacy mode in BotFather (/setprivacy).</i>"]
    rows = [[_btn(_radio(rule == "members", "Everyone"), cb("gq", gid, "m")),
             _btn(_radio(rule != "members", "Users & staff"), cb("gq", gid, "r"))],
            [_btn(_radio(dl != "group", "Send in private"), cb("gd", gid, "p")),
             _btn(_radio(dl == "group", "Send in group"), cb("gd", gid, "g"))],
            [_btn("▶️ Resume" if paused else "⏸ Pause", cb("gp", gid, 0 if paused else 1))],
            [_btn("✖ Remove (the bot leaves)", cb("gx", gid))],
            _back("gr")]
    return "\n".join(lines), _kb(rows)


def group_remove_confirm(ctx: AdminCtx, gid):
    """'Remove this group?' (gone: says so)."""
    g = _find_group(ctx, gid)
    if g is None:
        return "👪 <b>Remove a group</b>\n\n<i>That group is no longer allowed.</i>", _kb([_back("gr")])
    text = (f"✖ <b>Remove this group?</b>\n\n<b>{e(clip(_gtitle(g), 64))}</b> <code>{int(g['id'])}</code>\n"
            "<i>The bot leaves it and stops answering there. Jobs already running finish.</i>")
    return text, _kb([[_btn("✖ Yes, remove", cb("gk", g["id"])), _btn("⬅️ Keep", cb("gc", g["id"]))]])


def group_added(gid: int, title) -> tuple[str, InlineKeyboardMarkup]:
    """The private message to the staff member who added the bot to a group that isn't allowed."""
    text = (f"👪 <b>You added me to a group</b>\n<b>{e(clip(_gtitle({'id': gid, 'title': title}), 64))}</b> "
            f"<code>{int(gid)}</code>\n<i>Allow it to use me there? You can change who may use me and "
            "where apps are sent in /admin → 👪 Groups.</i>")
    return text, _kb([[_btn("✅ Allow", cb("ga", gid)), _btn("🚫 Ignore", cb("gi", gid))]])


def group_added_done(gid: int, title, outcome: str) -> str:
    """That message after it was answered: allowed / ignored / gone (no keyboard)."""
    word = {"allowed": "✅ Allowed", "ignored": "🚫 Ignored"}.get(outcome, "⌛ No longer waiting")
    return f"👪 <b>{e(clip(_gtitle({'id': gid, 'title': title}), 64))}</b> <code>{int(gid)}</code>\n{word}"


GROUP_DENIAL_HTML = {
    "banned": BANNED_HTML,
    "roles_only": "🔒 <b>Here I'm only for the bot's users.</b> <i>Ask its admins for access.</i>",
    "group_off": "⏸ <i>I'm not taking apps in this group right now.</i>",
}


def group_denial(decision: str, settings=None, *, uid: int = 0, name=None,
                 bot_username=None) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """The one short answer to a refused user's own /start in a group (access.GROUP_DECISIONS):
    terms gives the rights notice addressed to uid (ui.group_terms), maintenance the text."""
    if decision == "terms":
        return ui.group_terms(uid, name)
    if decision == "maintenance":
        return f"🛠 <b>Maintenance</b>\n<i>{maint_html(_d(settings))}</i>", None
    return GROUP_DENIAL_HTML.get(decision, GROUP_DENIAL_HTML["group_off"]), None


def group_denial_alert(decision: str, settings=None) -> str:
    """Plain alert (<= 200 characters) for a refused button press in a group."""
    if decision in ("banned", "maintenance", "terms"):
        return denial_alert(decision, settings)
    return {"roles_only": "🔒 Here I'm only for the bot's users. Ask its admins for access."}.get(
        decision, "⏸ I'm not taking apps in this group right now.")


VIEWS = {
    "home": _home, "acc": _access, "ch": _channels_view, "ft": _features, "lm": _limits,
    "us": _users, "rq": _requests, "mt": _maintenance, "st": _stats, "bc": _broadcast,
    "au": _audit, "tx": _texts, "card": _card, "gr": _groups_view, "gcard": _group_card,
}


def render(view: str, ctx: AdminCtx) -> tuple[str, InlineKeyboardMarkup]:
    """Text (HTML, <= 4096) and keyboard of one panel view: 'home', a SECTIONS code, 'card' or
    'gcard' (the group card of ctx.group).
    A section the actor has no permission for renders home instead (the caller alerts)."""
    if view in SECTIONS and not section_ok(view, ctx.perms):
        view = "home"
    if view == "card" and "users" not in _perms(ctx.perms):
        view = "home"
    if view == "gcard" and not section_ok("gr", ctx.perms):
        view = "home"
    fn = VIEWS.get(view, _home)
    text, kb = fn(ctx)
    if ulen(text) > MAX_TEXT:  # never expected: every list above is cut; last resort, whole lines
        text = "\n".join(fit_lines(text.split("\n"), TARGET_TEXT))
    return text, kb
