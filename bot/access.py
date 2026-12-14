"""Roles, access modes, features, limits, the users registry, audit and stats.

Pure logic plus small JSON files under STATE_DIR (mounted into the bot only, never into the
worker). No aiogram import: the panel (bot/admin.py) and the middleware (bot/main.py) call this.

Owners are the ids in ALLOWED_USER_IDS. They are never stored as a role, and nothing here can
demote, ban, limit or lock them out. Everybody else is admin, manager or user (stored in
users.json) or a guest (no role).

Fail closed: a corrupt, unparsable, oversized or wrong-type settings.json or users.json is
renamed to <name>.bad (the copy from an earlier incident moves to <name>.bad.1, so at most two
are kept and the last one is never lost to the next), logged once at ERROR (no contents) and the
bot runs for the owners only (`Store.degraded`) until an owner clears it (`Store.clear_bad`). After
a restart, a <name>.bad with no <name> next to it keeps the bot degraded.

A quarantined users.json is salvaged at load: every entry that still decodes (a truncated file,
a stray hand edit) is cleaned and kept, so roles and bans survive the owner's "Accept current
state" (`Store.salvaged` has the counts for the panel). Where one id appears twice, the most
restrictive entry wins (banned, then the lower role).

Concurrency: every mutator is synchronous and quick. The bot holds `Store.lock` (one
asyncio.Lock) around mutations that must not interleave with another await.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from common import options as opt

log = logging.getLogger("access")

MB = 1024 * 1024
DAY = 86400

# ---------------------------------------------------------------- roles and permissions

OWNER, ADMIN, MANAGER, USER, GUEST = "owner", "admin", "manager", "user", "guest"
ROLES = (OWNER, ADMIN, MANAGER, USER)
STORED_ROLES = (ADMIN, MANAGER, USER)        # owners come from the environment only
STAFF_ROLES = (OWNER, ADMIN, MANAGER)
RANK = {OWNER: 4, ADMIN: 3, MANAGER: 2, USER: 1, GUEST: 0}
ROLE_EMOJI = {OWNER: "\U0001F451", ADMIN: "\U0001F6E1", MANAGER: "\U0001F9F0", USER: "\U0001F464",
              GUEST: "\U0001F6B6"}

PERMS: dict[str, frozenset] = {
    "settings": frozenset((OWNER, ADMIN)),          # access, channels, features, limits, maintenance, texts
    "admins": frozenset((OWNER,)),                  # grant/remove admin
    "managers": frozenset((OWNER, ADMIN)),          # grant/remove manager
    "users": frozenset((OWNER, ADMIN, MANAGER)),    # grant/remove user, requests, ban, reset today
    "broadcast": frozenset((OWNER, ADMIN)),
    "stats": frozenset(STAFF_ROLES),
    "queue": frozenset(STAFF_ROLES),
    "cancel_any": frozenset(STAFF_ROLES),           # managers: not staff jobs (see can_cancel)
    "audit": frozenset((OWNER, ADMIN)),
}
# The permission needed to give or take each role.
ROLE_PERM = {ADMIN: "admins", MANAGER: "managers", USER: "users", GUEST: "users"}


def has_perm(role: str, perm: str) -> bool:
    return role in PERMS.get(perm, ())


def is_staff_role(role: str) -> bool:
    return role in STAFF_ROLES


def tier_of(role: str) -> str:
    """Limit tier: "staff", "user" or "guest"."""
    if role in STAFF_ROLES:
        return "staff"
    return USER if role == USER else GUEST


# ---------------------------------------------------------------- decisions

OK = "ok"
BANNED = "banned"
MAINTENANCE = "maintenance"
TERMS = "terms"
NEED_MEMBER = "need_member"
REQUEST = "request"
PENDING = "pending"
CLOSED = "closed"
DECISIONS = (OK, BANNED, MAINTENANCE, TERMS, NEED_MEMBER, REQUEST, PENDING, CLOSED)
# Store.group_access only (besides OK, BANNED, TERMS, MAINTENANCE):
GROUP_OFF = "group_off"        # groups disabled, group not allowed, or paused
ROLES_ONLY = "roles_only"      # the group's rule is "roles" and the sender has none
GROUP_DECISIONS = (OK, BANNED, GROUP_OFF, ROLES_ONLY, TERMS, MAINTENANCE)

# ---------------------------------------------------------------- features

GUEST_MODES = ("none", "members", "request", "open")
AUDIENCES = ("everyone", "users", "staff", "owners")

# code -> (label, emoji), in panel order
FEATURES: dict[str, tuple[str, str]] = {
    "tweaks": ("Tweaks and add-ons", "\U0001F9E9"),
    "icon": ("App icon", "\U0001F5BC"),
    "plists": ("Plist merge and entitlements", "\U0001F4C4"),
    "basic": ("Basic options", "⚙️"),
    "advanced": ("Advanced options", "\U0001F527"),
    "game": ("Game settings", "\U0001F3AE"),
    "edits": ("Name, version and bundle ID", "✏️"),
    "library": ("Tweak library", "\U0001F4DA"),
    "presets": ("Presets", "\U0001F516"),
    "again": ("Patch again", "\U0001F501"),
    "commands": ("Reply commands", "⌨️"),
}
FEATURE_CODES = tuple(FEATURES)
# Never allowed inside a group (they read or write the user's private library, presets, recipes).
PRIVATE_ONLY = frozenset(("library", "presets", "again", "commands"))

# The add-on kinds of bot/main.py (spec fields) and the feature each needs.
KIND_FEATURE = {"files": "tweaks", "icon": "icon", "plist": "plists", "entitlements": "plists",
                "cyan": "tweaks"}
# A .cyan options file can carry injected files, an icon, a merge plist, entitlements, toggles
# and text values (worker/safety.check_cyan_file), so it needs every one of those features.
CYAN_FEATURES = frozenset(("tweaks", "icon", "plists", "basic", "edits"))


def feature_of_kind(kind: str) -> Optional[str]:
    """The feature an add-on kind (files, cyan, icon, plist, entitlements) needs, or None."""
    return KIND_FEATURE.get(kind)


def features_of_kind(kind: str) -> frozenset:
    """Every feature an add-on kind needs (a .cyan needs several)."""
    if kind == "cyan":
        return CYAN_FEATURES
    code = KIND_FEATURE.get(kind)
    return frozenset((code,)) if code else frozenset()


def feature_of_option(key: str) -> Optional[str]:
    """The feature an option key (common/options.py) belongs to, or None for an unknown key."""
    if key in opt.TOGGLES:
        return "basic"
    if key in opt.ADVANCED_TOGGLES or key == "compress":
        return "advanced"
    if key in opt.PLIST_TOGGLES:
        return "game"
    if key in opt.VALUES:
        return "edits"   # name, version, bundle id (random one too) and min iOS
    return None


def features_used(spec: dict) -> set:
    """The features a job spec (bot/main.py's job.json) uses.

    Add-ons by kind, options by key. A Thin the job turned on by itself when a tweak arrived
    (thin not in spec["touched"]) is part of the tweak, not a basic option. The path features
    (library, presets, again, commands) leave no trace in a spec: the bot checks them with
    feature_ok on each path. An optional spec["used"] list of feature codes is added as is.
    """
    used: set = set()
    if not isinstance(spec, dict):
        return used
    files = spec.get("files")
    if isinstance(files, list) and files:
        used.add("tweaks")
    cyan = spec.get("cyan")
    if isinstance(cyan, list) and cyan:
        used |= CYAN_FEATURES
    for kind in ("icon", "plist", "entitlements"):
        if spec.get(kind):
            used.add(KIND_FEATURE[kind])
    touched = spec.get("touched")
    touched = set(k for k in touched if isinstance(k, str)) if isinstance(touched, list) else set()
    raw = spec.get("options")
    for key in opt.clean_options(raw if isinstance(raw, dict) else {}):
        if key == "thin" and "thin" not in touched and "tweaks" in used:
            continue
        code = feature_of_option(key)
        if code:
            used.add(code)
    extra = spec.get("used")
    if isinstance(extra, list):
        used |= {c for c in extra if isinstance(c, str) and c in FEATURES}
    return used


def audience_allows(audience: str, role: str) -> bool:
    if role == OWNER:
        return True
    if audience == "everyone":
        return True
    if audience == "users":
        return role in (USER, ADMIN, MANAGER)
    if audience == "staff":
        return role in STAFF_ROLES
    return False  # "owners" (or anything unknown)


def next_audience(audience: str) -> str:
    """everyone -> users -> staff -> owners -> everyone (the panel's tap cycle)."""
    i = AUDIENCES.index(audience) if audience in AUDIENCES else -1
    return AUDIENCES[(i + 1) % len(AUDIENCES)]


# ---------------------------------------------------------------- limits

@dataclass(frozen=True)
class Hard:
    """The environment's hard limits: the panel can tighten them, never exceed them."""
    upload_mb: int
    max_files: int
    max_queue: int

    @classmethod
    def from_config(cls, cfg) -> "Hard":
        return cls(upload_mb=max(1, int(cfg.max_upload) // MB), max_files=max(0, int(cfg.max_files)),
                   max_queue=max(1, int(cfg.max_queue)))


@dataclass(frozen=True)
class Limits:
    upload: int      # bytes, per file
    daily: int       # jobs per UTC day, 0 = no limit
    staging: int     # unfinished jobs (staging + queued + running), 0 = no limit (staff)
    addons: int      # add-ons per job (.deb/.dylib/.zip/.cyan)
    priority: int    # spec["priority"]: 0 staff, 1 everybody else
    queue: int       # queued + running jobs over which a Start is refused (env MAX_QUEUE for staff)


DAILY_MAX = 1000
STAGING_MAX = 5
LIMIT_KEYS = ("upload_mb", "daily_jobs", "staging", "addons")


def limit_bounds(key: str, hard: Hard) -> tuple[int, int]:
    """(min, max) of a tier limit, or of "queue"."""
    return {
        "upload_mb": (1, hard.upload_mb),
        "daily_jobs": (0, DAILY_MAX),
        "staging": (1, STAGING_MAX),
        "addons": (0, hard.max_files),
        "queue": (1, hard.max_queue),
    }[key]


# ---------------------------------------------------------------- settings

SETTINGS_FILE = "settings.json"
USERS_FILE = "users.json"
AUDIT_FILE = "audit.jsonl"
STATS_FILE = "stats.json"
SETTINGS_MAX_BYTES = 1 * MB
# users.json: 5000 entries with 32-character names and usernames reach about 2 MB, so its cap is
# above the settings cap (a legitimately full registry must never look oversized).
USERS_MAX_BYTES = 4 * MB
STATS_MAX_BYTES = 1 * MB
AUDIT_READ_BYTES = 1 * MB

MAX_CHANNELS = 5
CHANNEL_TITLE_MAX = 64
CHANNEL_LINK_MAX = 128
MAINT_TEXT_MAX = 300
WELCOME_EXTRA_MAX = 500
_LINK_RE = re.compile(r"^https://t\.me/[A-Za-z0-9_+/\-]{1,100}$")

MAX_GROUPS = 20
MAX_PENDING_GROUPS = 10
GROUP_TITLE_MAX = 64
GROUP_RULES = ("members", "roles")
GROUP_DELIVER = ("private", "group")
GROUP_RULE_DEFAULT = "members"     # what allow_group gives a new group
GROUP_RULE_FALLBACK = "roles"      # what a stored rule that is not valid becomes (fail closed)
GROUP_KEYS = ("rule", "deliver", "paused", "title")   # set_group's keys


def is_group_chat(chat_id) -> bool:
    """A group or supergroup id (negative). Private chat ids are the user id (positive)."""
    return isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id < 0


def valid_group_id(chat_id) -> bool:
    return is_group_chat(chat_id) and abs(chat_id) < 10 ** 16


def clean_text(value, limit: int, multiline: bool = False) -> str:
    """Strip control and bidi/format characters, trim, clip to limit characters.

    multiline keeps single newlines (at most two in a row); everything else is one line."""
    if not isinstance(value, str):
        return ""
    out = []
    for ch in value:
        if ch == "\n" and multiline:
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp"):
            if ch in "\t\r\n" or cat in ("Zl", "Zp"):
                out.append(" ")
            continue
        out.append(ch)
    s = "".join(out)
    if multiline:
        s = "\n".join(" ".join(line.split()) for line in s.split("\n"))
        s = re.sub(r"\n{3,}", "\n\n", s).strip()
    else:
        s = " ".join(s.split())
    return s[:limit].strip()


def _int(v, default: int, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        return default
    return max(lo, min(hi, v))


def _bool(v, default: bool) -> bool:
    return v if isinstance(v, bool) else default


def _choice(v, choices: tuple, default: str) -> str:
    return v if isinstance(v, str) and v in choices else default


def defaults(hard: Hard) -> dict:
    """Default settings: guests none, so only owners (and stored roles) use the bot."""
    return {
        "v": 1,
        "access": {"guests": "none", "users_need_membership": False, "membership_rule": "any",
                   "deny_reply": "silent", "terms": True},
        "channels": [],
        "features": {code: "everyone" for code in FEATURE_CODES},
        "limits": {
            "user": {"upload_mb": hard.upload_mb, "daily_jobs": 20, "staging": 1,
                     "addons": hard.max_files},
            "guest": {"upload_mb": min(1024, hard.upload_mb), "daily_jobs": 5, "staging": 1,
                      "addons": min(10, hard.max_files)},
            "queue": hard.max_queue,
        },
        "maintenance": {"on": False, "text": ""},
        "texts": {"welcome_extra": ""},
        "groups": {"enabled": False, "leave_unknown": True, "list": [], "pending": []},
    }


def clean_channel(raw) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    cid = raw.get("id")
    if isinstance(cid, bool) or not isinstance(cid, int) or cid == 0 or abs(cid) >= 10 ** 16:
        return None
    link = raw.get("link") if isinstance(raw.get("link"), str) else ""
    link = link.strip()
    if len(link) > CHANNEL_LINK_MAX or not _LINK_RE.match(link):
        link = ""
    return {"id": cid, "title": clean_text(raw.get("title"), CHANNEL_TITLE_MAX) or str(cid),
            "link": link}


def clean_group(raw) -> Optional[dict]:
    """One groups.list entry, or None when its id is not a group id. A wrong rule becomes
    "roles" (fail closed), a wrong deliver "private"; can_read is True, False or None (unknown);
    gone (the bot was removed from the group) is informational only."""
    if not isinstance(raw, dict) or not valid_group_id(raw.get("id")):
        return None
    cid = raw["id"]
    can = raw.get("can_read")
    return {"id": cid, "title": clean_text(raw.get("title"), GROUP_TITLE_MAX) or str(cid),
            "rule": _choice(raw.get("rule"), GROUP_RULES, GROUP_RULE_FALLBACK),
            "deliver": _choice(raw.get("deliver"), GROUP_DELIVER, "private"),
            "paused": _bool(raw.get("paused"), False),
            "can_read": can if isinstance(can, bool) else None,
            "gone": _bool(raw.get("gone"), False)}


def clean_pending_group(raw) -> Optional[dict]:
    if not isinstance(raw, dict) or not valid_group_id(raw.get("id")):
        return None
    return {"id": raw["id"], "title": clean_text(raw.get("title"), GROUP_TITLE_MAX) or str(raw["id"])}


def _normalize_groups(raw) -> dict:
    g = raw if isinstance(raw, dict) else {}
    out = {"enabled": _bool(g.get("enabled"), False), "leave_unknown": _bool(g.get("leave_unknown"), True),
           "list": [], "pending": []}
    seen: set = set()
    for x in g.get("list") if isinstance(g.get("list"), list) else []:
        x = clean_group(x)
        if x is not None and x["id"] not in seen and len(out["list"]) < MAX_GROUPS:
            seen.add(x["id"])
            out["list"].append(x)
    for x in g.get("pending") if isinstance(g.get("pending"), list) else []:
        x = clean_pending_group(x)
        if x is not None and x["id"] not in seen and len(out["pending"]) < MAX_PENDING_GROUPS:
            seen.add(x["id"])
            out["pending"].append(x)
    return out


def normalize(raw, hard: Hard) -> dict:
    """Settings from anything: unknown keys dropped, wrong types -> default, values clamped,
    strings cleaned. Never raises."""
    d = defaults(hard)
    if not isinstance(raw, dict):
        return d
    a = raw.get("access") if isinstance(raw.get("access"), dict) else {}
    da = d["access"]
    d["access"] = {
        "guests": _choice(a.get("guests"), GUEST_MODES, da["guests"]),
        "users_need_membership": _bool(a.get("users_need_membership"), da["users_need_membership"]),
        "membership_rule": _choice(a.get("membership_rule"), ("any", "all"), da["membership_rule"]),
        "deny_reply": _choice(a.get("deny_reply"), ("silent", "message"), da["deny_reply"]),
        "terms": _bool(a.get("terms"), da["terms"]),
    }
    chans, seen = [], set()
    for c in raw.get("channels") if isinstance(raw.get("channels"), list) else []:
        c = clean_channel(c)
        if c is not None and c["id"] not in seen and len(chans) < MAX_CHANNELS:
            seen.add(c["id"])
            chans.append(c)
    d["channels"] = chans
    f = raw.get("features") if isinstance(raw.get("features"), dict) else {}
    d["features"] = {code: _choice(f.get(code), AUDIENCES, "everyone") for code in FEATURE_CODES}
    lim = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    for t in ("user", "guest"):
        src = lim.get(t) if isinstance(lim.get(t), dict) else {}
        d["limits"][t] = {k: _int(src.get(k), d["limits"][t][k], *limit_bounds(k, hard))
                          for k in LIMIT_KEYS}
    d["limits"]["queue"] = _int(lim.get("queue"), d["limits"]["queue"], *limit_bounds("queue", hard))
    m = raw.get("maintenance") if isinstance(raw.get("maintenance"), dict) else {}
    d["maintenance"] = {"on": _bool(m.get("on"), False),
                        "text": clean_text(m.get("text"), MAINT_TEXT_MAX, multiline=True)}
    tx = raw.get("texts") if isinstance(raw.get("texts"), dict) else {}
    d["texts"] = {"welcome_extra": clean_text(tx.get("welcome_extra"), WELCOME_EXTRA_MAX, multiline=True)}
    d["groups"] = _normalize_groups(raw.get("groups"))
    return d


# Paths set_setting accepts (the panel's knobs). Channels have their own functions.
SETTING_PATHS = (
    ("access", "guests"), ("access", "users_need_membership"), ("access", "membership_rule"),
    ("access", "deny_reply"), ("access", "terms"),
    *(("features", c) for c in FEATURE_CODES),
    *(("limits", t, k) for t in ("user", "guest") for k in LIMIT_KEYS),
    ("limits", "queue"),
    ("maintenance", "on"), ("maintenance", "text"),
    ("texts", "welcome_extra"),
    ("groups", "enabled"), ("groups", "leave_unknown"),
)

# ---------------------------------------------------------------- users registry

MAX_USERS = 5000
NAME_MAX = 32
SEEN_SAVE_SEC = 60
MAX_PENDING = 50
REQUEST_EVERY = DAY
BROADCAST_STALE = 180 * DAY
JANITOR_GONE = 90 * DAY            # guests who can't use the bot and weren't seen for this long
JANITOR_BANNED = 30 * DAY          # banned users, counted from the ban
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")


def utc_day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def seconds_to_utc_midnight(t: float) -> int:
    """Seconds until the daily count resets (00:00 UTC)."""
    return int(DAY - (int(t) % DAY)) or DAY


def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0 or v > 1e11:
        return None
    return float(v) if isinstance(v, float) else int(v)


def clean_entry(raw) -> Optional[dict]:
    """One users.json entry, cleaned (unknown keys dropped)."""
    if not isinstance(raw, dict):
        return None
    e: dict = {}
    if raw.get("role") in STORED_ROLES:
        e["role"] = raw["role"]
    if raw.get("banned") is True:
        e["banned"] = True
        b = _num(raw.get("banned_at"))
        if b is not None:
            e["banned_at"] = b
    e["name"] = clean_text(raw.get("name"), NAME_MAX)
    u = raw.get("username")
    if isinstance(u, str) and _USERNAME_RE.match(u):
        e["username"] = u
    for k in ("first", "last"):
        n = _num(raw.get(k))
        e[k] = n if n is not None else 0
    day = raw.get("day")
    e["day"] = day if isinstance(day, str) and _DAY_RE.match(day) else ""
    for k in ("today", "total"):
        n = raw.get(k)
        e[k] = n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 10 ** 9 else 0
    if raw.get("terms") is True:
        e["terms"] = True
    for k in ("req", "asked"):
        n = _num(raw.get(k))
        if n:
            e[k] = n
    if raw.get("blocked") is True:
        e["blocked"] = True
    if e.get("banned"):
        e.pop("role", None)
        e.pop("req", None)
    return e


def _uid(key) -> Optional[int]:
    if isinstance(key, str) and key.isdigit() and 0 < len(key) <= 20:
        return int(key)
    return None


def _strictness(e: dict) -> tuple:
    """Higher is more restrictive: banned first, then the lower role."""
    role = e.get("role") if e.get("role") in STORED_ROLES else GUEST
    return (bool(e.get("banned")), -RANK[role])


# A users.json key: "<digits>": with an unescaped opening quote (json.dump escapes every quote
# inside a string, so a name can never fake one).
_KEY_RE = re.compile(r'(?<!\\)"(\d{1,20})"\s*:\s*')


def salvage_users(text: str) -> dict:
    """{uid: raw entry} from a damaged users.json: a strict parse when it is still a JSON object,
    else every '"<id>": {...}' that decodes on its own. Duplicates keep the most restrictive."""
    try:
        whole = json.loads(text)
    except (ValueError, RecursionError):
        whole = None
    if isinstance(whole, dict):
        pairs = list(whole.items())
    else:
        pairs = []
        dec = json.JSONDecoder()
        for m in _KEY_RE.finditer(text):
            try:
                v, _ = dec.raw_decode(text, m.end())
            except (ValueError, RecursionError):
                continue
            if isinstance(v, dict):
                pairs.append((m.group(1), v))
    out: dict = {}
    for k, v in pairs:
        uid = _uid(k)
        if uid is None or clean_entry(v) is None:
            continue
        old = out.get(uid)
        if old is None or _strictness(clean_entry(v)) > _strictness(clean_entry(old)):
            out[uid] = v
    return out


# ---------------------------------------------------------------- file helpers

def write_json_atomic(path: str, data, mode: int = 0o600) -> None:
    """tmp + fsync + rename, mode 0600. Creates the folder (0700) when missing."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class BadFile(Exception):
    pass


MISSING = object()   # read_json_capped: the file does not exist (a JSON null is a real value)


def read_json_capped(path: str, limit: int):
    """The parsed JSON at path; MISSING when the file does not exist. BadFile when it is not a
    regular file, too big, or not valid UTF-8 JSON."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return MISSING
    except OSError as e:
        raise BadFile(type(e).__name__)
    if not os.path.isfile(path) or os.path.islink(path):
        raise BadFile("not a file")
    if st.st_size > limit:
        raise BadFile("too big")
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError as e:
        raise BadFile(type(e).__name__)
    if len(data) > limit:
        raise BadFile("too big")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise BadFile(type(e).__name__)


# ---------------------------------------------------------------- the store

class Store:
    """Settings + users registry + audit + stats for one bot.

    state_dir: STATE_DIR. owners: ALLOWED_USER_IDS. hard: env limits. now: the clock (tests
    inject one)."""

    def __init__(self, state_dir: str, owners: Iterable[int], hard: Hard,
                 now: Callable[[], float] = time.time):
        self.dir = state_dir
        self.owners = frozenset(int(o) for o in owners)
        self.hard = hard
        self.now = now
        self.lock = asyncio.Lock()
        self.bad: set = set()            # file names found unreadable: owners only until cleared
        self.salvaged: Optional[dict] = None   # {entries, roles, bans} kept from users.json.bad
        self.settings: dict = defaults(hard)
        self.users: dict[int, dict] = {}
        self._dirty = False
        self._last_save = 0.0
        self._audit_lines = 0
        self.stats: dict = {}
        self.load()

    # ------------------------------------------------------------ loading and saving

    def p(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def _quarantine(self, name: str, why: str) -> None:
        log.error("state file %s unreadable (%s): renamed to .bad, owners only", name, why)
        try:
            if os.path.lexists(self.p(name + ".bad")):
                os.replace(self.p(name + ".bad"), self.p(name + ".bad.1"))   # keep the older copy
        except OSError as e:
            log.error("could not keep the older copy of %s: %s", name, type(e).__name__)
        try:
            os.replace(self.p(name), self.p(name + ".bad"))
        except OSError as e:
            log.error("could not rename state file %s: %s", name, type(e).__name__)
        self.bad.add(name)

    def _load_file(self, name: str, limit: int):
        """The raw dict of a state file, or None (missing or bad; bad ones are quarantined)."""
        try:
            raw = read_json_capped(self.p(name), limit)
        except BadFile as e:
            self._quarantine(name, str(e))
            return None
        if raw is MISSING:
            if os.path.exists(self.p(name + ".bad")):
                self.bad.add(name)   # quarantined before a restart and not cleared yet
            return None
        if not isinstance(raw, dict) or ("v" in raw and raw.get("v") != 1 and name == SETTINGS_FILE):
            self._quarantine(name, "wrong type")
            return None
        return raw

    def load(self) -> None:
        self.bad = set()
        raw = self._load_file(SETTINGS_FILE, SETTINGS_MAX_BYTES)
        self.settings = normalize(raw, self.hard) if raw is not None else defaults(self.hard)
        raw = self._load_file(USERS_FILE, USERS_MAX_BYTES)
        self.salvaged = None
        if USERS_FILE in self.bad:
            raw = self._salvage_users()
        self.users = self._clean_users(raw or {})
        if USERS_FILE in self.bad:
            self.salvaged = {
                "entries": len(self.users),
                "roles": sum(1 for e in self.users.values() if e.get("role")),
                "bans": sum(1 for e in self.users.values() if e.get("banned")),
            }
            log.warning("salvaged %d users.json entries (%d roles, %d bans)", self.salvaged["entries"],
                        self.salvaged["roles"], self.salvaged["bans"])
        self.stats = self._load_stats()
        self._audit_lines = self._count_audit()

    def _clean_users(self, raw: dict) -> dict:
        users: dict[int, dict] = {}
        for k, v in raw.items():
            uid, e = (k if isinstance(k, int) else _uid(k)), clean_entry(v)
            if uid is not None and e is not None:
                if uid in self.owners:
                    e.pop("role", None)
                    e.pop("banned", None)
                    e.pop("banned_at", None)
                users[uid] = e
        return users

    def _salvage_users(self) -> Optional[dict]:
        """What still decodes in users.json.bad (bounded read, no contents logged); None when
        nothing can be read."""
        path = self.p(USERS_FILE + ".bad")
        try:
            if not os.path.isfile(path) or os.path.islink(path):
                return None
            with open(path, "rb") as f:
                data = f.read(USERS_MAX_BYTES)
        except OSError as e:
            log.error("could not read users.json.bad: %s", type(e).__name__)
            return None
        try:
            return salvage_users(data.decode("utf-8", errors="replace"))
        except Exception as e:   # never let a damaged file stop the bot
            log.error("could not salvage users.json.bad: %s", type(e).__name__)
            return None

    @property
    def degraded(self) -> bool:
        """A state file was unreadable: only owners use the bot (panel warning)."""
        return bool(self.bad)

    def save_settings(self) -> None:
        """No-op while settings.json is quarantined: writing a fresh file would end owners-only
        mode at the next restart without an owner deciding it (clear_bad does)."""
        if SETTINGS_FILE in self.bad:
            return
        write_json_atomic(self.p(SETTINGS_FILE), self.settings)

    def save_users(self) -> None:
        """No-op while users.json is quarantined (see save_settings): changes stay in memory."""
        if USERS_FILE in self.bad:
            self._dirty = False
            return
        data = {str(uid): e for uid, e in self.users.items()}
        write_json_atomic(self.p(USERS_FILE), data)
        self._dirty = False
        self._last_save = self.now()

    def _save_users_soon(self, important: bool) -> None:
        self._dirty = True
        if important or self.now() - self._last_save >= SEEN_SAVE_SEC:
            self._try_save_users()

    def _try_save_users(self) -> None:
        try:
            self.save_users()
        except OSError as e:
            log.error("could not save users: %s", type(e).__name__)

    def flush(self) -> None:
        """Write users.json if seen() left changes unsaved (call periodically and on shutdown)."""
        if self._dirty:
            self._try_save_users()

    def clear_bad(self, actor: int) -> bool:
        """An owner accepts the current state after a bad file: both files are written again and
        the bot leaves owners-only mode. The registry written includes what load salvaged from
        users.json.bad (see `salvaged`). The .bad copies stay on disk for inspection."""
        if actor not in self.owners:
            return False
        bad, self.bad = self.bad, set()
        try:
            self.save_settings()
            self.save_users()
        except OSError as e:
            self.bad = bad
            log.error("could not save state: %s", type(e).__name__)
            return False
        self.audit(actor, "clear_bad")
        return True

    # ------------------------------------------------------------ roles

    def is_owner(self, uid: int) -> bool:
        return uid in self.owners

    def entry(self, uid: int) -> dict:
        """A copy of the registry entry ({} when unknown)."""
        return dict(self.users.get(uid) or {})

    def role_of(self, uid: int) -> str:
        if uid in self.owners:
            return OWNER
        if self.bad:
            return GUEST
        e = self.users.get(uid)
        if not e or e.get("banned"):
            return GUEST
        return e.get("role") if e.get("role") in STORED_ROLES else GUEST

    def is_staff(self, uid: int) -> bool:
        return self.role_of(uid) in STAFF_ROLES

    def is_banned(self, uid: int) -> bool:
        return uid not in self.owners and bool((self.users.get(uid) or {}).get("banned"))

    def perm(self, uid: int, perm: str) -> bool:
        return has_perm(self.role_of(uid), perm)

    def can_manage(self, actor: int, target: int) -> bool:
        """actor may act on target: staff, not themselves, target not an owner, strictly below."""
        if actor == target or target in self.owners:
            return False
        a = self.role_of(actor)
        if a not in STAFF_ROLES:
            return False
        return RANK[a] > RANK[self._stored_role(target)]

    def _stored_role(self, uid: int) -> str:
        """The role as stored (ignores degraded mode): for hierarchy checks on targets."""
        if uid in self.owners:
            return OWNER
        e = self.users.get(uid) or {}
        return e.get("role") if e.get("role") in STORED_ROLES else GUEST

    def _check_target(self, actor: int, target: int, need: Iterable[str]) -> str:
        if actor == target:
            return "self"
        if target in self.owners:
            return "owner"
        a = self.role_of(actor)
        if a not in STAFF_ROLES:
            return "perm"
        for p in need:
            if not has_perm(a, p):
                return "perm"
        if RANK[a] <= RANK[self._stored_role(target)]:
            return "rank"
        return ""

    def _ensure(self, uid: int) -> dict:
        e = self.users.get(uid)
        if e is None:
            t = self.now()
            e = {"name": "", "first": t, "last": 0, "day": "", "today": 0, "total": 0}
            self._evict_for_new()
            self.users[uid] = e
        return e

    def set_role(self, actor: int, target: int, role: Optional[str]) -> tuple[bool, str]:
        """Give target a stored role (admin, manager, user) or remove it (None).

        Reasons: self, owner, perm, rank, bad_role, banned, same."""
        if role is not None and role not in STORED_ROLES:
            return False, "bad_role"
        if actor == target:
            return False, "self"
        if target in self.owners:
            return False, "owner"
        old = self._stored_role(target)
        new = role or GUEST
        why = self._check_target(actor, target, (ROLE_PERM[old], ROLE_PERM[new]))
        if why:
            return False, why
        if RANK[self.role_of(actor)] <= RANK[new]:
            return False, "rank"
        if self.is_banned(target):
            return False, "banned"
        if old == new:
            return False, "same"
        e = self._ensure(target)
        if role is None:
            e.pop("role", None)
        else:
            e["role"] = role
            e.pop("req", None)
        self._save_users_soon(True)
        self.audit(actor, "role", target, new)
        return True, ""

    def set_banned(self, actor: int, target: int, banned: bool) -> tuple[bool, str]:
        """Ban (removes any stored role and pending request) or unban.

        Banning staff needs the power to remove their role. Reasons: self, owner, perm, rank, same."""
        if actor == target:
            return False, "self"
        if target in self.owners:
            return False, "owner"
        old = self._stored_role(target)
        why = self._check_target(actor, target, ("users", ROLE_PERM[old]))
        if why:
            return False, why
        if self.is_banned(target) == banned:
            return False, "same"
        e = self._ensure(target)
        if banned:
            e["banned"] = True
            e["banned_at"] = self.now()
            e.pop("role", None)
            e.pop("req", None)
        else:
            e.pop("banned", None)
            e.pop("banned_at", None)
        self._save_users_soon(True)
        self.audit(actor, "ban" if banned else "unban", target)
        return True, ""

    def reset_today(self, actor: int, target: int) -> tuple[bool, str]:
        """Give back today's jobs. Owners are never limited, so nothing to reset for them."""
        why = self._check_target(actor, target, ("users",))
        if why:
            return False, why
        e = self._ensure(target)
        e["today"] = 0
        self._save_users_soon(True)
        self.audit(actor, "reset_today", target)
        return True, ""

    def can_cancel(self, actor: int, job_owner: int) -> bool:
        """Cancel someone else's job: cancel_any; managers not a staff member's job."""
        if actor == job_owner:
            return True
        a = self.role_of(actor)
        if not has_perm(a, "cancel_any"):
            return False
        if a == MANAGER and self.is_staff(job_owner):
            return False
        return True

    # ------------------------------------------------------------ registry

    def seen(self, uid: int, name: Optional[str] = None, username: Optional[str] = None,
             keep_blocked: bool = False) -> dict:
        """Record an update from uid (first name, username, last seen). Returns a copy.

        Saves at most once per SEEN_SAVE_SEC unless something important changed. A private update
        clears 'blocked' (they can be messaged again); keep_blocked=True (group activity) keeps it."""
        t = self.now()
        new = uid not in self.users
        if new and len(self.users) >= MAX_USERS and not self._evictable():
            return {"name": clean_text(name, NAME_MAX), "last": t}
        e = self._ensure(uid)
        e["name"] = clean_text(name, NAME_MAX) or e.get("name", "")
        if isinstance(username, str) and _USERNAME_RE.match(username):
            e["username"] = username
        else:
            e.pop("username", None)
        e["last"] = t
        unblocked = False if keep_blocked else bool(e.pop("blocked", None))  # talk to the bot again: save now
        self._save_users_soon(unblocked)
        return dict(e)

    def _evictable(self) -> list:
        return [uid for uid, e in self.users.items()
                if uid not in self.owners and not e.get("role") and not e.get("banned") and not e.get("req")]

    def _evict_for_new(self) -> None:
        while len(self.users) >= MAX_USERS:
            cands = self._evictable()
            if not cands:
                return
            oldest = min(cands, key=lambda u: self.users[u].get("last") or 0)
            del self.users[oldest]

    def mark_blocked(self, uid: int, blocked: bool = True) -> None:
        e = self.users.get(uid)
        if e is None or bool(e.get("blocked")) == blocked:
            return
        if blocked:
            e["blocked"] = True
        else:
            e.pop("blocked", None)
        self._save_users_soon(True)

    def accept_terms(self, uid: int) -> None:
        e = self._ensure(uid)
        if not e.get("terms"):
            e["terms"] = True
            self._save_users_soon(True)

    def find_user(self, query: str) -> Optional[int]:
        """A user id from "123", "@name" or "name" (registry usernames, case-insensitive)."""
        if not isinstance(query, str):
            return None
        q = query.strip()
        if q.lstrip("-").isdigit():
            uid = int(q)
            return uid if 0 < uid < 10 ** 16 else None
        q = q.lstrip("@").lower()
        if not _USERNAME_RE.match(q or "-"):
            return None
        for uid, e in self.users.items():
            if (e.get("username") or "").lower() == q:
                return uid
        return None

    def users_by(self, kind: str) -> list[tuple[int, dict]]:
        """Panel lists: staff, users, banned, requests, guests. Each (uid, entry copy)."""
        out = []
        if kind == "staff":
            ids = set(self.owners) | {u for u, e in self.users.items()
                                      if e.get("role") in (ADMIN, MANAGER) and not e.get("banned")}
            out = [(u, self.entry(u)) for u in ids]
            out.sort(key=lambda x: (-RANK[self._stored_role(x[0])], (x[1].get("name") or "").lower(), x[0]))
            return out
        for uid, e in self.users.items():
            if uid in self.owners:
                continue
            if kind == "users" and e.get("role") == USER and not e.get("banned"):
                out.append((uid, dict(e)))
            elif kind == "banned" and e.get("banned"):
                out.append((uid, dict(e)))
            elif kind == "requests" and e.get("req") and not e.get("banned") and not e.get("role"):
                out.append((uid, dict(e)))
            elif (kind == "guests" and not e.get("role") and not e.get("banned")
                  and not e.get("req")):
                out.append((uid, dict(e)))
        if kind == "requests":
            out.sort(key=lambda x: x[1].get("req") or 0)
        else:
            out.sort(key=lambda x: -(x[1].get("last") or 0))
        return out

    def counts(self) -> dict:
        c = {"known": len(self.users), "staff": 0, "users": 0, "banned": 0, "requests": 0, "guests": 0}
        c["staff"] = len(self.owners)
        for uid, e in self.users.items():
            if uid in self.owners:
                continue
            if e.get("banned"):
                c["banned"] += 1
            elif e.get("role") in (ADMIN, MANAGER):
                c["staff"] += 1
            elif e.get("role") == USER:
                c["users"] += 1
            elif e.get("req"):
                c["requests"] += 1
            else:
                c["guests"] += 1
        return c

    # ------------------------------------------------------------ decisions

    def channels(self) -> list[dict]:
        return [dict(c) for c in self.settings["channels"]]

    def needs_membership(self, uid: int) -> bool:
        """Should the caller look up channel membership before access()? Never for staff,
        banned users or in degraded mode; never without channels."""
        if uid in self.owners or self.bad or self.is_banned(uid) or not self.settings["channels"]:
            return False
        role = self.role_of(uid)
        if role in STAFF_ROLES:
            return False
        if role == USER:
            return bool(self.settings["access"]["users_need_membership"])
        return self.settings["access"]["guests"] == "members"

    def access(self, uid: int, member: Optional[bool] = None) -> str:
        """ok, banned, maintenance, terms, need_member, request, pending or closed.

        member: the channel membership result when needs_membership(uid) (None = unknown, which
        counts as not a member). Terms come last and only gate job handlers (not /start)."""
        if uid in self.owners:
            return OK
        if self.bad:
            return CLOSED
        if self.is_banned(uid):
            return BANNED
        role = self.role_of(uid)
        if self.settings["maintenance"]["on"] and role not in STAFF_ROLES:
            return MAINTENANCE
        if role in STAFF_ROLES:
            return OK
        acc = self.settings["access"]
        e = self.users.get(uid) or {}
        if role == USER:
            if self.needs_membership(uid) and member is not True:
                return NEED_MEMBER
        else:
            mode = acc["guests"]
            if mode == "none":
                return CLOSED
            if mode == "members":
                if not self.settings["channels"]:
                    return CLOSED
                if member is not True:
                    return NEED_MEMBER
            elif mode == "request":
                return PENDING if e.get("req") else REQUEST
            elif mode != "open":
                return CLOSED
        if acc["terms"] and not e.get("terms"):
            return TERMS
        return OK

    def limits(self, uid: int, chat_id: Optional[int] = None) -> Limits:
        """The user's tier limits. chat_id (a group) changes nothing today: in a group with rule
        members someone without a role is a guest and gets the guest tier, as in private."""
        role = self.role_of(uid)
        if role in STAFF_ROLES:
            return Limits(upload=self.hard.upload_mb * MB, daily=0, staging=0,
                          addons=self.hard.max_files, priority=0, queue=self.hard.max_queue)
        t = self.settings["limits"][USER if role == USER else GUEST]
        return Limits(upload=t["upload_mb"] * MB, daily=t["daily_jobs"], staging=t["staging"],
                      addons=t["addons"], priority=1, queue=self.settings["limits"]["queue"])

    def feature_ok(self, uid: int, code: str, chat_id: Optional[int] = None) -> bool:
        """uid may use the feature. In a group (chat_id < 0) the PRIVATE_ONLY features are
        never allowed, not even for owners."""
        if is_group_chat(chat_id) and code in PRIVATE_ONLY:
            return False
        if uid in self.owners:
            return True
        if code not in FEATURES:
            return False
        return audience_allows(self.settings["features"].get(code, "everyone"), self.role_of(uid))

    def allowed_features(self, uid: int, chat_id: Optional[int] = None) -> frozenset:
        return frozenset(c for c in FEATURE_CODES if self.feature_ok(uid, c, chat_id))

    def missing_features(self, uid: int, spec: dict, chat_id: Optional[int] = None) -> list[str]:
        """Feature codes a spec uses that uid may not use (in chat_id), in panel order."""
        allowed = self.allowed_features(uid, chat_id)
        used = features_used(spec)
        return [c for c in FEATURE_CODES if c in used and c not in allowed]

    # ------------------------------------------------------------ daily jobs

    def jobs_today(self, uid: int) -> int:
        e = self.users.get(uid)
        if not e or e.get("day") != utc_day(self.now()):
            return 0
        return int(e.get("today") or 0)

    def daily_left(self, uid: int) -> Optional[int]:
        """Jobs left today, or None when there is no daily limit."""
        lim = self.limits(uid).daily
        if lim <= 0:
            return None
        return max(0, lim - self.jobs_today(uid))

    def count_job(self, uid: int) -> None:
        """A job was queued: count it for today (UTC) and in total."""
        e = self._ensure(uid)
        day = utc_day(self.now())
        if e.get("day") != day:
            e["day"], e["today"] = day, 0
        e["today"] = int(e.get("today") or 0) + 1
        e["total"] = int(e.get("total") or 0) + 1
        self._save_users_soon(True)

    # ------------------------------------------------------------ requests

    def request_access(self, uid: int) -> tuple[bool, str]:
        """A guest asks for access. Reasons: mode, banned, not_guest, pending, too_soon, full."""
        if uid in self.owners or self.role_of(uid) != GUEST:
            return False, "not_guest"
        if self.is_banned(uid):
            return False, "banned"
        if self.bad or self.settings["access"]["guests"] != "request":
            return False, "mode"
        e = self.users.get(uid) or {}
        if e.get("req"):
            return False, "pending"
        t = self.now()
        if e.get("asked") and t - e["asked"] < REQUEST_EVERY:
            return False, "too_soon"
        if len(self.users_by("requests")) >= MAX_PENDING:
            return False, "full"
        e = self._ensure(uid)
        e["req"] = t
        e["asked"] = t
        self._save_users_soon(True)
        return True, ""

    def pending_requests(self) -> list[tuple[int, dict]]:
        return self.users_by("requests")

    def approve(self, actor: int, target: int) -> tuple[bool, str]:
        """Pending request -> role user. Reasons: none (no pending request) and set_role's."""
        e = self.users.get(target) or {}
        if not e.get("req"):
            return False, "none"
        why = self._check_target(actor, target, ("users",))
        if why:
            return False, why
        e = self._ensure(target)
        e.pop("req", None)
        e["role"] = USER
        self._save_users_soon(True)
        self.audit(actor, "approve", target)
        return True, ""

    def deny(self, actor: int, target: int, ban: bool = False) -> tuple[bool, str]:
        """Clear a pending request (they may ask again after REQUEST_EVERY), optionally ban."""
        e = self.users.get(target) or {}
        if not e.get("req"):
            return False, "none"
        why = self._check_target(actor, target, ("users",))
        if why:
            return False, why
        e.pop("req", None)
        if ban:
            e["banned"] = True
            e["banned_at"] = self.now()
            e.pop("role", None)
        self._save_users_soon(True)
        self.audit(actor, "deny_ban" if ban else "deny", target)
        return True, ""

    # ------------------------------------------------------------ settings changes

    def set_setting(self, actor: int, path: tuple, value) -> tuple[bool, str]:
        """Change one knob (see SETTING_PATHS); the value is normalized (clamped). Reasons: perm,
        degraded (an owner must clear_bad first), bad_path, io."""
        if not self.perm(actor, "settings"):
            return False, "perm"
        if self.bad:
            return False, "degraded"
        path = tuple(path)
        if path not in SETTING_PATHS:
            return False, "bad_path"
        raw = json.loads(json.dumps(self.settings))
        node = raw
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
        new = normalize(raw, self.hard)
        stored = new
        for k in path:
            stored = stored[k]
        return self._commit_settings(actor, new, "set", ".".join(path), stored)

    def _commit_settings(self, actor: int, new: dict, act: str, what: str, value) -> tuple[bool, str]:
        old = self.settings
        self.settings = new
        try:
            self.save_settings()
        except OSError as e:
            self.settings = old
            log.error("could not save settings: %s", type(e).__name__)
            return False, "io"
        if isinstance(value, str):
            shown = f"{len(value)} chars" if what in ("maintenance.text", "texts.welcome_extra") else value
        else:
            shown = value
        self.audit(actor, act, None, f"{what}={shown}")
        return True, ""

    def add_channel(self, actor: int, chat_id: int, title: str, link: str = "") -> tuple[bool, str]:
        """Add or update a channel. Reasons: perm, degraded, bad, full, io."""
        if not self.perm(actor, "settings"):
            return False, "perm"
        if self.bad:
            return False, "degraded"
        c = clean_channel({"id": chat_id, "title": title, "link": link})
        if c is None:
            return False, "bad"
        chans = [dict(x) for x in self.settings["channels"]]
        for i, x in enumerate(chans):
            if x["id"] == c["id"]:
                chans[i] = c
                break
        else:
            if len(chans) >= MAX_CHANNELS:
                return False, "full"
            chans.append(c)
        raw = json.loads(json.dumps(self.settings))
        raw["channels"] = chans
        return self._commit_settings(actor, normalize(raw, self.hard), "channel_add", "channel", c["id"])

    def remove_channel(self, actor: int, chat_id: int) -> tuple[bool, str]:
        """Reasons: perm, degraded, none, io."""
        if not self.perm(actor, "settings"):
            return False, "perm"
        if self.bad:
            return False, "degraded"
        chans = [dict(x) for x in self.settings["channels"] if x["id"] != chat_id]
        if len(chans) == len(self.settings["channels"]):
            return False, "none"
        raw = json.loads(json.dumps(self.settings))
        raw["channels"] = chans
        return self._commit_settings(actor, normalize(raw, self.hard), "channel_remove", "channel", chat_id)

    # ------------------------------------------------------------ groups

    def groups_enabled(self) -> bool:
        """The groups switch as set (group_access also refuses non-owners in degraded mode)."""
        return bool(self.settings["groups"]["enabled"])

    def group(self, chat_id) -> Optional[dict]:
        """A copy of the allowed group's entry, or None when it is not in the list."""
        for g in self.settings["groups"]["list"]:
            if g["id"] == chat_id:
                return dict(g)
        return None

    def groups(self) -> list[dict]:
        return [dict(g) for g in self.settings["groups"]["list"]]

    def pending_groups(self) -> list[dict]:
        return [dict(g) for g in self.settings["groups"]["pending"]]

    def is_pending_group(self, chat_id) -> bool:
        return any(g["id"] == chat_id for g in self.settings["groups"]["pending"])

    def group_access(self, uid: int, chat_id) -> str:
        """ok, banned, group_off, roles_only, terms or maintenance for uid writing in chat_id.

        group_off (for everybody, owners too): groups disabled, the group not allowed or
        paused, or degraded mode for anyone but an owner. Channel membership is never needed
        inside a group. Rule members: anyone not banned (no role = guest tier); rule roles:
        user and up. Terms apply to non-staff as in private."""
        if not self.groups_enabled():
            return GROUP_OFF
        g = self.group(chat_id)
        if g is None or g["paused"]:
            return GROUP_OFF
        if uid in self.owners:
            return OK
        if self.bad:
            return GROUP_OFF
        if self.is_banned(uid):
            return BANNED
        role = self.role_of(uid)
        if g["rule"] != "members" and role == GUEST:
            return ROLES_ONLY
        if self.settings["maintenance"]["on"] and role not in STAFF_ROLES:
            return MAINTENANCE
        if role in STAFF_ROLES:
            return OK
        e = self.users.get(uid) or {}
        if self.settings["access"]["terms"] and not e.get("terms"):
            return TERMS
        return OK

    def _groups_raw(self) -> dict:
        return json.loads(json.dumps(self.settings))

    def _group_guard(self, actor: int) -> str:
        if not self.perm(actor, "settings"):
            return "perm"
        if self.bad:
            return "degraded"
        return ""

    def allow_group(self, actor: int, chat_id: int, title: str = "", rule: str = GROUP_RULE_DEFAULT,
                    deliver: str = "private") -> tuple[bool, str]:
        """Allow a group (or update the title of an allowed one); drops it from pending.
        Reasons: perm, degraded, bad, full, io."""
        why = self._group_guard(actor)
        if why:
            return False, why
        if not valid_group_id(chat_id) or rule not in GROUP_RULES or deliver not in GROUP_DELIVER:
            return False, "bad"
        raw = self._groups_raw()
        lst = raw["groups"]["list"]
        for x in lst:
            if x["id"] == chat_id:
                if title:
                    x["title"] = title
                x["gone"] = False
                break
        else:
            if len(lst) >= MAX_GROUPS:
                return False, "full"
            lst.append({"id": chat_id, "title": title, "rule": rule, "deliver": deliver,
                        "paused": False, "can_read": None, "gone": False})
        raw["groups"]["pending"] = [x for x in raw["groups"]["pending"] if x["id"] != chat_id]
        return self._commit_settings(actor, normalize(raw, self.hard), "group_allow", "group", chat_id)

    def remove_group(self, actor: int, chat_id: int) -> tuple[bool, str]:
        """Take a group off the list (the bot should leave it). Reasons: perm, degraded, none, io."""
        why = self._group_guard(actor)
        if why:
            return False, why
        raw = self._groups_raw()
        lst = raw["groups"]["list"]
        keep = [x for x in lst if x["id"] != chat_id]
        if len(keep) == len(lst):
            return False, "none"
        raw["groups"]["list"] = keep
        return self._commit_settings(actor, normalize(raw, self.hard), "group_remove", "group", chat_id)

    def set_group(self, actor: int, chat_id: int, key: str, value) -> tuple[bool, str]:
        """Change one key of an allowed group: rule ("members"/"roles"), deliver
        ("private"/"group"), paused (bool) or title (str). Reasons: perm, degraded, none,
        bad_key, bad_value, io."""
        why = self._group_guard(actor)
        if why:
            return False, why
        if key not in GROUP_KEYS:
            return False, "bad_key"
        ok = {"rule": lambda v: v in GROUP_RULES, "deliver": lambda v: v in GROUP_DELIVER,
              "paused": lambda v: isinstance(v, bool), "title": lambda v: isinstance(v, str)}[key]
        if not ok(value):
            return False, "bad_value"
        raw = self._groups_raw()
        for x in raw["groups"]["list"]:
            if x["id"] == chat_id:
                x[key] = value
                break
        else:
            return False, "none"
        shown = f"{len(value)} chars" if key == "title" else value
        return self._commit_settings(actor, normalize(raw, self.hard), "group_set",
                                     f"group {chat_id} {key}", shown)

    def add_pending_group(self, actor: int, chat_id: int, title: str = "") -> tuple[bool, str]:
        """Staff (perm settings) added the bot to a group that is not allowed: remember it so
        the panel can offer Allow. The oldest pending one is dropped when MAX_PENDING_GROUPS are
        waiting. Reasons: perm, degraded, bad, allowed (already in the list), io."""
        why = self._group_guard(actor)
        if why:
            return False, why
        if not valid_group_id(chat_id):
            return False, "bad"
        if self.group(chat_id) is not None:
            return False, "allowed"
        raw = self._groups_raw()
        pend = [x for x in raw["groups"]["pending"] if x["id"] != chat_id]
        pend.append({"id": chat_id, "title": title})
        raw["groups"]["pending"] = pend[-MAX_PENDING_GROUPS:]
        return self._commit_settings(actor, normalize(raw, self.hard), "group_pending", "group", chat_id)

    def remove_pending_group(self, actor: int, chat_id: int) -> tuple[bool, str]:
        """Ignore a pending group. Reasons: perm, degraded, none, io."""
        why = self._group_guard(actor)
        if why:
            return False, why
        raw = self._groups_raw()
        pend = raw["groups"]["pending"]
        keep = [x for x in pend if x["id"] != chat_id]
        if len(keep) == len(pend):
            return False, "none"
        raw["groups"]["pending"] = keep
        return self._commit_settings(actor, normalize(raw, self.hard), "group_ignore", "group", chat_id)

    def _system_group_change(self, raw: dict, act: str, what: str, value) -> bool:
        """A change the bot makes by itself (migration, can_read, gone): saved and audited with
        by=0 (the bot). False in degraded mode or on a write error (memory unchanged)."""
        if self.bad:
            return False
        ok, _ = self._commit_settings(0, normalize(raw, self.hard), act, what, value)
        return ok

    def migrate_group(self, old_id: int, new_id: int) -> bool:
        """A group became a supergroup: move its entry (allowed or pending) to the new id. When
        the new id is already listed, the old entry's settings win and the duplicate goes.
        False when nothing changed."""
        if not valid_group_id(old_id) or not valid_group_id(new_id) or old_id == new_id:
            return False
        raw = self._groups_raw()
        g = raw["groups"]
        hit = False
        for name in ("list", "pending"):
            if any(x["id"] == old_id for x in g[name]):
                hit = True
                g[name] = [x for x in g[name] if x["id"] != new_id]
                for x in g[name]:
                    if x["id"] == old_id:
                        x["id"] = new_id
        if not hit:
            return False
        if any(x["id"] == new_id for x in g["list"]):
            g["pending"] = [x for x in g["pending"] if x["id"] != new_id]
        return self._system_group_change(raw, "group_migrate", f"group {old_id}", new_id)

    def _set_group_field(self, chat_id: int, key: str, value) -> bool:
        raw = self._groups_raw()
        for x in raw["groups"]["list"]:
            if x["id"] == chat_id:
                if x.get(key) == value and type(x.get(key)) is type(value):
                    return False
                x[key] = value
                break
        else:
            return False
        return self._system_group_change(raw, "group_state", f"group {chat_id} {key}", value)

    def set_group_can_read(self, chat_id: int, can_read: Optional[bool]) -> bool:
        """Can the bot read every message there (admin, or privacy mode off)? None = unknown.
        False when nothing changed or the group is not allowed."""
        if can_read is not None and not isinstance(can_read, bool):
            return False
        return self._set_group_field(chat_id, "can_read", can_read)

    def set_group_gone(self, chat_id: int, gone: bool) -> bool:
        """The bot was removed from (or re-added to) an allowed group. Informational: the entry
        stays, access does not depend on it. False when nothing changed."""
        if not isinstance(gone, bool):
            return False
        return self._set_group_field(chat_id, "gone", gone)

    # ------------------------------------------------------------ broadcast

    def broadcast_targets(self, audience: str) -> list[int]:
        """everyone (known), users (users + staff) or staff. Never banned or blocked users, nor
        anyone not seen for BROADCAST_STALE (owners always)."""
        t = self.now()
        ids = set(self.owners)
        for uid, e in self.users.items():
            if uid in self.owners:
                continue
            if e.get("banned") or e.get("blocked"):
                continue
            if t - (e.get("last") or 0) > BROADCAST_STALE:
                continue
            role = self.role_of(uid)
            if audience == "staff" and role not in STAFF_ROLES:
                continue
            if audience == "users" and role == GUEST:
                continue
            if audience not in ("everyone", "users", "staff"):
                continue
            ids.add(uid)
        for uid in list(ids):
            if uid in self.owners and (self.users.get(uid) or {}).get("blocked"):
                ids.discard(uid)
        return sorted(ids)

    # ------------------------------------------------------------ janitor

    def keep_user_files(self, uid: int) -> bool:
        """Keep <jobs>/.library|.presets|.recipes/<uid>.json? Always in degraded mode, for owners
        and stored roles. Banned: 30 days after the ban. Guests: while guests may use the bot
        (open or members mode) or seen in the last 90 days. Unknown ids (evicted from a full
        registry, or a lost state folder): yes, the files are tiny and a lost registry must not
        cost everybody their library."""
        if uid in self.owners or self.bad:
            return True
        e = self.users.get(uid)
        if e is None:
            return True
        t = self.now()
        if e.get("banned"):
            since = e.get("banned_at") or e.get("last") or 0
            return t - since <= JANITOR_BANNED
        if e.get("role") in STORED_ROLES:
            return True
        if self.settings["access"]["guests"] in ("open", "members"):
            return True
        return t - (e.get("last") or 0) <= JANITOR_GONE

    # ------------------------------------------------------------ audit

    def _count_audit(self) -> int:
        try:
            with open(self.p(AUDIT_FILE), "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def audit(self, by: int, act: str, target: Optional[int] = None, detail=None) -> None:
        """One line per admin action. detail is clipped to 120 characters."""
        rec: dict = {"t": int(self.now()), "by": int(by), "act": clean_text(act, 32)}
        if target is not None:
            rec["target"] = int(target)
        if detail is not None:
            rec["detail"] = clean_text(str(detail), 120)
        try:
            os.makedirs(self.dir, mode=0o700, exist_ok=True)
            path = self.p(AUDIT_FILE)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write((json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            self._audit_lines += 1
            if self._audit_lines > 1200:
                self._trim_audit()
        except OSError as e:
            log.error("could not write audit: %s", type(e).__name__)

    def _trim_audit(self, keep: int = 1000) -> None:
        lines = self._read_audit_lines()
        lines = lines[-keep:]
        tmp = f"{self.p(AUDIT_FILE)}.{secrets.token_hex(4)}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write("".join(line + "\n" for line in lines).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.p(AUDIT_FILE))
        self._audit_lines = len(lines)

    def _read_audit_lines(self) -> list[str]:
        try:
            with open(self.p(AUDIT_FILE), "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - AUDIT_READ_BYTES))
                data = f.read(AUDIT_READ_BYTES)
        except OSError:
            return []
        lines = [line.rstrip("\r") for line in data.decode("utf-8", "replace").split("\n")]
        if size > AUDIT_READ_BYTES and lines:
            lines = lines[1:]   # the first one is cut
        return [line for line in lines if line.strip()]

    def read_audit(self, n: int = 20) -> list[dict]:
        """The last n audit entries, newest first."""
        out = []
        for line in reversed(self._read_audit_lines()):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("by"), int) and isinstance(rec.get("act"), str):
                out.append(rec)
                if len(out) >= n:
                    break
        return out

    # ------------------------------------------------------------ stats

    def _load_stats(self) -> dict:
        try:
            raw = read_json_capped(self.p(STATS_FILE), STATS_MAX_BYTES)
        except BadFile as e:
            log.error("stats file unreadable (%s): starting over", e)
            return {}
        out: dict = {}
        if raw is MISSING:
            return out
        if not isinstance(raw, dict):
            return out
        for day, d in raw.items():
            if not (isinstance(day, str) and _DAY_RE.match(day) and isinstance(d, dict)):
                continue
            rec = {k: d.get(k) if isinstance(d.get(k), int) and not isinstance(d.get(k), bool)
                   and d.get(k) >= 0 else 0 for k in ("jobs", "ok", "failed", "cancelled", "users")}
            reasons = d.get("reasons") if isinstance(d.get("reasons"), dict) else {}
            rec["reasons"] = {k: v for k, v in reasons.items()
                              if isinstance(k, str) and _REASON_RE.match(k)
                              and isinstance(v, int) and not isinstance(v, bool) and v >= 0}
            u = d.get("u")
            if isinstance(u, list):
                rec["u"] = [x for x in u if isinstance(x, int) and not isinstance(x, bool)][:MAX_USERS]
            out[day] = rec
        return out

    def record_job(self, uid: int, state: str, reason: Optional[str] = None) -> None:
        """A job finished (done, failed or cancelled): count it in today's stats."""
        day = utc_day(self.now())
        rec = self.stats.get(day)
        if rec is None:
            rec = {"jobs": 0, "ok": 0, "failed": 0, "cancelled": 0, "users": 0, "reasons": {}, "u": []}
            self.stats[day] = rec
            for d in sorted(self.stats)[:-30]:
                del self.stats[d]
            for d, r in self.stats.items():
                if d != day:
                    r.pop("u", None)   # distinct users are counted only for the current day
        rec["jobs"] += 1
        key = {"done": "ok", "failed": "failed", "cancelled": "cancelled"}.get(state)
        if key:
            rec[key] += 1
        if reason and isinstance(reason, str) and _REASON_RE.match(reason):
            reasons = rec.setdefault("reasons", {})
            if reason in reasons or len(reasons) < 30:
                reasons[reason] = reasons.get(reason, 0) + 1
        u = rec.setdefault("u", [])
        if uid not in u and len(u) < MAX_USERS:
            u.append(int(uid))
            rec["users"] = len(u)
        try:
            write_json_atomic(self.p(STATS_FILE), self.stats)
        except OSError as e:
            log.error("could not save stats: %s", type(e).__name__)

    def stats_summary(self, days: int = 1) -> dict:
        """Totals over the last `days` UTC days (today included)."""
        t = self.now()
        want = {utc_day(t - i * DAY) for i in range(max(1, days))}
        out = {"jobs": 0, "ok": 0, "failed": 0, "cancelled": 0, "users": 0, "reasons": {}}
        for day, rec in self.stats.items():
            if day not in want:
                continue
            for k in ("jobs", "ok", "failed", "cancelled", "users"):
                out[k] += rec.get(k, 0)
            for r, n in rec.get("reasons", {}).items():
                out["reasons"][r] = out["reasons"].get(r, 0) + n
        return out


_REASON_RE = re.compile(r"^[a-z0-9_]{1,32}$")
