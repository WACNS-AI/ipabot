"""Everything the bot shows: texts, keyboards and the callback grammar.

Pure functions only: no I/O and no network calls. main.py gathers the facts
(spec, status, file sizes, limits) into a Ctx and asks render() for the text and
keyboard of one view. Every dynamic value is escaped with e() and every text is
budgeted (messages 4096, captions 1024) after escaping, so a hostile file name,
Info.plist string or log line can neither inject formatting nor push a message
over Telegram's limits.

Callback data: '<tag>:<verb>[:<a>[:<b>]]', tag = the last 6 hex characters of the
job id. parse_cb() checks the shape, the verb whitelist and the arguments;
valid_args() adds the range check that needs the current number of add-ons.
Library items are addressed by their 6-hex id only (never by a Telegram file id).
"""

from __future__ import annotations

import hashlib
import html
import math
import os
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from common import commands as cmds
from common import options as opt

MAX_TEXT = 4096
TARGET_TEXT = 3800
MAX_CAPTION = 1024
MB = 1024 * 1024

VIEWS = ("home", "opts", "adv", "details", "files", "library", "prompt", "rename", "discard", "again", "receiving",
         "queued",
         "running", "cancelling", "kill", "uploading", "done", "failed", "cancelled")


class Html(str):
    """A string that is already safe HTML (built by this module, e.g. by notice())."""


# ---------- escaping and budgeting ----------

_BIDI = frozenset("؜‎‏‪‫‬‭‮⁦⁧⁨⁩"
                  "﻿  ")


def _clean(s) -> str:
    """Drop control, bidi/format-override and surrogate characters."""
    s = "" if s is None else str(s)
    return "".join(ch for ch in s
                   if ch not in _BIDI and unicodedata.category(ch) not in ("Cc", "Cs"))


def e(s) -> str:
    """Escape any value for Telegram HTML, after stripping control and bidi characters."""
    return html.escape(_clean(s), quote=False)


def ulen(s: str) -> int:
    """Length as Telegram counts it (UTF-16 code units); never less than len(s)."""
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def clip(raw, n: int) -> str:
    """Shorten raw text so that its escaped form fits in n characters (adds '…').

    It works on the raw text, so it can never cut through an HTML entity.
    """
    s = _clean(raw)
    if ulen(e(s)) <= n:
        return s
    if n < 1:
        return ""
    total, cut = 1, 0  # 1 for the '…'
    for ch in s:
        w = ulen(e(ch))
        if total + w > n:
            break
        total += w
        cut += 1
    return s[:cut] + "…"


def fit_lines(lines: list[str], budget: int, keep: str = "start",
              max_lines: Optional[int] = None) -> list[str]:
    """Keep whole (already escaped) lines so that '\\n'.join(result) fits in budget.

    Dropped lines are replaced by one '<i>…and {k} more</i>' line, at the end
    (keep='start') or at the beginning (keep='end').
    """
    lines = list(lines)

    def size(ls: list[str]) -> int:
        return sum(ulen(x) for x in ls) + max(len(ls) - 1, 0)

    if (max_lines is None or len(lines) <= max_lines) and size(lines) <= budget:
        return lines
    marker_w = ulen(f"<i>…and {len(lines)} more</i>") + 1
    order = lines if keep == "start" else lines[::-1]
    kept: list[str] = []
    used = marker_w
    for line in order:
        if max_lines is not None and len(kept) >= max_lines:
            break
        w = ulen(line) + 1
        if used + w > budget:
            break
        kept.append(line)
        used += w
    if marker_w > budget:
        return []
    marker = f"<i>…and {len(lines) - len(kept)} more</i>"
    return kept + [marker] if keep == "start" else [marker] + kept[::-1]


def _short(s, n: int) -> str:
    """Escaped value cut to n raw characters (for a single field shown in a line)."""
    s = _clean(s)
    return e(s if len(s) <= n else s[:n - 1] + "…")


def _plain(s, n: int) -> str:
    """Plain text (button labels, alerts) cut to n characters."""
    s = _clean(s)
    return s if len(s) <= n else s[:n - 1] + "…"


def _mb(n) -> str:
    try:
        v = max(int(n), 0) / MB
    except (TypeError, ValueError):
        return "?"
    return f"{v:.1f}" if v < 10 else f"{v:.0f}"


def _size(n) -> str:
    try:
        n = max(int(n), 0)
    except (TypeError, ValueError):
        return "?"
    if n < 1024:
        return f"{n} B"
    if n < MB:
        return f"{n // 1024} KB"
    if n < 1024 * MB:
        return f"{n / MB:.1f} MB"
    return f"{n / (1024 * MB):.2f} GB"


def _dur(sec) -> str:
    try:
        s = max(int(sec), 0)
    except (TypeError, ValueError):
        return "?"
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def _num(x) -> Optional[float]:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _finite(x) -> Optional[float]:
    v = _num(x)
    return v if v is not None and math.isfinite(v) else None


def _int(x, lo: int, hi: int) -> Optional[int]:
    """x when it is a real int (not a bool) in lo..hi, else None."""
    return x if isinstance(x, int) and not isinstance(x, bool) and lo <= x <= hi else None


def _clock(sec) -> str:
    """'0:42', '12:05', '1:02:03'."""
    v = _finite(sec)
    s = int(max(v, 0)) if v is not None else 0
    if s < 3600:
        return f"{s // 60}:{s % 60:02d}"
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


BAR_ON, BAR_OFF = "▰", "▱"


def bar(pct, width: int = 10) -> str:
    """'▰▰▰▰▱▱▱▱▱▱ 42%' for an int pct (clamped to 0..100); '' for anything else."""
    if not isinstance(pct, int) or isinstance(pct, bool):
        return ""
    if not isinstance(width, int) or isinstance(width, bool) or not 1 <= width <= 50:
        width = 10
    p = max(0, min(100, pct))
    on = p * width // 100
    return f"{BAR_ON * on}{BAR_OFF * (width - on)} {p}%"


def _n(count, word: str, plural: Optional[str] = None) -> str:
    """'No extensions', '1 extension', '9 extensions'."""
    try:
        count = max(int(count), 0)
    except (TypeError, ValueError):
        count = 0
    many = plural or word + "s"
    if count == 0:
        return f"No {many}"
    return f"1 {word}" if count == 1 else f"{count} {many}"


def _mid(name, n: int) -> str:
    """Raw name cut to n characters in the middle, keeping the extension and the tail.

    'YTLite_5.0.1_iphoneos-arm.deb' -> 'YTLite_5.0.1_ipho…arm.deb'. Escape it at render time.
    """
    s = _clean(name)
    if len(s) <= n:
        return s
    if n < 3:
        return s[:n]
    ext = os.path.splitext(s)[1]
    tail = min(max(len(ext) + 3, n // 4), n // 2)
    return s[:n - 1 - tail] + "…" + s[len(s) - tail:]


def display_file_name(s) -> str:
    """Readable name of an uploaded file: the base name, any script, at most 100 characters.

    Control and bidi characters are dropped; escaping happens at render time.
    """
    s = _clean(s).replace("\\", "/").rsplit("/", 1)[-1].strip()
    if len(s) <= 100:
        return s
    root, ext = os.path.splitext(s)
    return root[:100 - len(ext)] + ext if 0 < len(ext) <= 20 else s[:100]


# ---------- callbacks ----------

CB_RE = re.compile(r"([0-9a-f]{6}):([a-z]{1,3}!?)(?::([0-9a-z]{1,6}))?(?::([0-9a-z]{1,6}))?")
_PAGES = ("h", "o", "a", "d", "f", "q", "b")  # b: the tweak library
_UPLOADS = ("k", "l", "x")
_INDEX_RE = re.compile(r"0|[1-9][0-9]{0,3}")
_H4_RE = re.compile(r"[0-9a-f]{4}")
LIB_ID_RE = re.compile(r"[0-9a-f]{6}")
# ra: Patch again; ra!: confirm replacing a job; rb: random bundle-id suffix
_NO_ARGS = ("go", "x", "x!", "k", "k!", "ra", "ra!", "rb")
# sv: save add-on i to the library; lb: add library item to the job; lr: remove library item;
# lc: rename a library item's command
VERBS = ("p", "t", "v", "u", "clr", "rm", "c", "sv", "lb", "lr", "lc") + _NO_ARGS


def tag_of(job_id: str) -> str:
    return job_id[-6:]


def h4(name: str) -> str:
    """First 4 hex characters of sha1(name): binds an rm index to a file name."""
    return hashlib.sha1(str(name).encode("utf-8", "surrogatepass")).hexdigest()[:4]


def _static_ok(verb: str, args: list[str]) -> bool:
    if verb in _NO_ARGS:
        return not args
    if verb in ("t", "rm", "sv"):
        if len(args) != 2:
            return False
        if verb == "t":
            return args[0] in TOGGLE_CODES and args[1] in ("0", "1")
        return bool(_INDEX_RE.fullmatch(args[0]) and _H4_RE.fullmatch(args[1]))
    if len(args) != 1:
        return False
    a = args[0]
    if verb in ("lb", "lr", "lc"):
        return bool(LIB_ID_RE.fullmatch(a))
    if verb == "p":
        return a in _PAGES
    if verb == "v":
        return a in opt.VALUE_CODES
    if verb == "u":
        return a in _UPLOADS
    if verb == "clr":
        return a in opt.VALUE_CODES or a in _UPLOADS
    if verb == "c":
        return a in {str(c) for c in opt.COMPRESS_CHOICES}
    return False


def valid_args(verb: str, args: list[str], n_items: int) -> bool:
    """Per-verb argument check; for rm and sv the index must also be < n_items.

    lb/lr/lc only check the id's shape: the caller looks it up in the user's library.
    """
    if verb not in VERBS or not isinstance(args, list) or not _static_ok(verb, args):
        return False
    if verb in ("rm", "sv"):
        return int(args[0]) < n_items
    return True


def parse_cb(data) -> Optional[tuple[str, str, list[str]]]:
    """(tag, verb, args) for well-formed panel callback data, else None. Never raises."""
    if not isinstance(data, str) or len(data.encode("utf-8", "surrogatepass")) > 64:
        return None
    m = CB_RE.fullmatch(data)
    if not m:
        return None
    tag, verb, a, b = m.groups()
    if verb not in VERBS or (b is not None and a is None):
        return None
    args = [x for x in (a, b) if x is not None]
    if not _static_ok(verb, args):
        return None
    return tag, verb, args


# ---------- context ----------

@dataclass
class View:
    name: str
    notice: Optional[str] = None      # one-time line on top; an Html from notice() is kept as is
    prompt_key: Optional[str] = None  # n v b m k l x (or name, version, bundle_id, min_os, icon, plist, entitlements);
    #                                   for View('rename'): the library item's 6-hex id
    error: Optional[str] = None       # prompt error line; an Html from notice('invalid') is kept as is


@dataclass
class Ctx:
    job_id: str = "0000000000-000000000000"
    spec: dict = field(default_factory=dict)
    status: dict = field(default_factory=dict)
    file_sizes: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)
    queue_pos: int = 0
    queue_total: int = 0
    now: float = 0.0
    pending: bool = False
    plist_keys: Optional[int] = None
    ent_keys: Optional[int] = None
    download: Optional[dict] = None         # {"got": bytes, "total": bytes} while the .ipa arrives
    upload_started: Optional[float] = None  # when send_document started (same clock as now)
    # the user's tweak library: [{"id": 6 hex, "name", "kind", "size"}, ...]; never pass file ids here
    library: list = field(default_factory=list)


_LIMIT_DEFAULTS = {"max_upload_mb": 1536, "max_unpacked_mb": 4096, "timeout_min": 10,
                   "max_files": 20, "max_queue": 3, "ttl_min": 60}


def _lim(limits, key: str) -> int:
    v = (limits or {}).get(key) if isinstance(limits, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else _LIMIT_DEFAULTS[key]


def _info(ctx: Ctx) -> dict:
    i = ctx.spec.get("info") if isinstance(ctx.spec, dict) else None
    return i if isinstance(i, dict) else {}


def _opts(ctx: Ctx) -> dict:
    return opt.clean_options(ctx.spec.get("options") or {})


def _strs(x) -> list[str]:
    return [str(v) for v in x] if isinstance(x, list) else []


def _ipa_stem(spec: dict) -> str:
    return os.path.splitext(str(spec.get("ipa_name") or "app.ipa"))[0] or "app"


def _display(ctx: Ctx) -> str:
    """Raw display name: the override, the Info.plist name, or the .ipa file name."""
    return _opts(ctx).get("name") or _info(ctx).get("name") or _ipa_stem(ctx.spec)


# Button labels (the panel wording; opt.TOGGLES keeps cyan's own names).
LABELS = {
    "e": "Remove extensions",
    "g": "Remove encrypted extensions",
    "w": "Remove Watch app",
    "s": "Fake-sign",
    "q": "Thin to arm64",
    "u": "No device limits",
    "d": "Documents",
    "i": "Ignore encryption check",
}
_COMPRESS_NAMES = {0: "Store", 1: "Fast", 6: "Normal", 9: "Max"}

# 🎮 Game: Info.plist toggles (opt.PLIST_TOGGLES), in display order.
GAME_CODES = tuple(opt.PLIST_SHORT)
_GAME_HELP = {
    "p": "unlocks 120 Hz on ProMotion iPhones",
    "gm": "lets iOS give the game priority",
    "fs": "full screen on iPad, no split view",
    "lg": "keeps the pre-iOS 26 look",
}


def toggle_key(code) -> Optional[str]:
    """Option key for a 't' callback code (cyan toggles and the game codes), else None."""
    if not isinstance(code, str):
        return None
    return opt.SHORT.get(code) or opt.PLIST_SHORT.get(code)


_key_of = toggle_key


def _label_of(code: str) -> str:
    if code in LABELS:
        return LABELS[code]
    return opt.PLIST_TOGGLES[opt.PLIST_SHORT[code]][2]


TOGGLE_CODES = frozenset(opt.SHORT) | frozenset(GAME_CODES)

TWEAK_EXTS = (".deb", ".dylib", ".zip")
THIN_HINT = " (recommended with tweaks)"
MAX_LIBRARY = 20

_KIND_BY_EXT = {".deb": "tweak", ".dylib": "dylib", ".zip": "bundle zip", ".cyan": "options file"}


def has_tweaks(spec) -> bool:
    """True when the job holds a .deb, .dylib or .zip add-on (Thin is then recommended)."""
    files = spec.get("files") if isinstance(spec, dict) else None
    return any(os.path.splitext(n)[1].lower() in TWEAK_EXTS for n in _strs(files))


def _library(ctx: Ctx) -> list[dict]:
    """The library items that can be shown: dicts with a 6-hex id, at most MAX_LIBRARY."""
    items = ctx.library if isinstance(ctx.library, list) else []
    out = []
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("id"), str) and LIB_ID_RE.fullmatch(it["id"]):
            out.append(it)
    return out[:MAX_LIBRARY]


def item_cmd(it) -> Optional[str]:
    """The item's command name ('cmd' in the library JSON, without '/') when it is well formed and
    not reserved, else None (the library is untrusted here)."""
    c = it.get("cmd") if isinstance(it, dict) else None
    return c if cmds.is_valid(c) and c not in cmds.RESERVED else None


def _addons(ctx: Ctx) -> list[tuple[str, str]]:
    """(name, kind) for every add-on, in spec order: files, .cyan, plist, entitlements, icon."""
    s = ctx.spec
    out = []
    for name in _strs(s.get("files")) + _strs(s.get("cyan")):
        out.append((name, _KIND_BY_EXT.get(os.path.splitext(name)[1].lower(), "file")))
    if s.get("plist"):
        out.append((str(s["plist"]), "plist merge"))
    if s.get("entitlements"):
        out.append((str(s["entitlements"]), "entitlements"))
    if s.get("icon"):
        out.append((str(s["icon"]), "icon"))
    return out


def _n_addons(ctx: Ctx) -> int:
    return len(_strs(ctx.spec.get("files"))) + len(_strs(ctx.spec.get("cyan")))


def _change_lines(o: dict) -> list[str]:
    """HTML lines for the selected changes, in opt.change_labels order."""
    lines = []
    if "name" in o:
        lines.append(f"• Name → <b>{_short(o['name'], 64)}</b>")
    for key, label in (("version", "Version"), ("bundle_id", "Bundle ID"), ("min_os", "Min iOS")):
        if key in o:
            lines.append(f"• {label} → <code>{_short(o[key], 160)}</code>")
    for code in "egwsqud":
        if o.get(opt.SHORT[code]):
            lines.append(f"• {LABELS[code]}")
    for code in GAME_CODES:
        if o.get(_key_of(code)):
            lines.append(f"• {e(_label_of(code))}")
    if "compress" in o:
        lines.append(f"• Compression {int(o['compress'])}")
    if o.get("ignore_encrypted"):
        lines.append(f"• {LABELS['i']}")
    return lines


def _change_plain(o: dict) -> list[str]:
    out = []
    for key, label in (("name", "Name"), ("version", "Version"), ("bundle_id", "Bundle ID"),
                       ("min_os", "Min iOS")):
        if key in o:
            out.append(f"{label} → {o[key]}")
    out += [LABELS[c] for c in "egwsqud" if o.get(opt.SHORT[c])]
    out += [_label_of(c) for c in GAME_CODES if o.get(_key_of(c))]
    if "compress" in o:
        out.append(f"Compression {int(o['compress'])}")
    if o.get("ignore_encrypted"):
        out.append(LABELS["i"])
    return out


# ---------- keyboards ----------

def _btn(text: str, tag: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{tag}:{data}")


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def _toggle(tag: str, code: str, o: dict, suffix: str = "") -> InlineKeyboardButton:
    on = bool(o.get(_key_of(code)))
    return _btn(f"{'✅' if on else '▫️'} {_label_of(code)}{suffix}", tag, f"t:{code}:{0 if on else 1}")


# ---------- views ----------

def _notice_html(n) -> str:
    if not n:
        return ""
    return n if isinstance(n, Html) else f"⚠️ <i>{e(clip(n, 300))}</i>"


def _home(ctx: Ctx, tag: str, notice) -> tuple[str, InlineKeyboardMarkup]:
    s, info, o = ctx.spec, _info(ctx), _opts(ctx)
    if info:
        head = [f"📦 <b>{_short(info.get('name') or _display(ctx), 64)}</b>"]
        if info.get("version"):
            head[0] += f" <code>{_short(info['version'], 64)}</code>"
        if info.get("build"):
            head[0] += f" <i>(build {_short(info['build'], 64)})</i>"
        second = []
        if info.get("bundle_id"):
            second.append(f"<code>{_short(info['bundle_id'], 64)}</code>")
        if info.get("min_os"):
            second.append(f"iOS {_short(info['min_os'], 64)}+")
        second.append(f"{_mb(s.get('ipa_size'))} MB")
        head.append(" · ".join(second))
        n_ext = info.get("n_ext") if isinstance(info.get("n_ext"), int) else 0
        watch = " · includes a Watch app" if info.get("has_watch") is True else ""
        head.append(f"🧩 {_n(n_ext, 'extension')}{watch}")
    elif not s.get("ipa"):  # the .ipa is still arriving: nothing has been read yet
        head = [f"📥 <b>Receiving</b> <code>{_short(s.get('ipa_name') or 'app.ipa', 100)}</code>",
                f"<i>{_mb(s.get('ipa_size'))} MB — large apps take a moment.</i>"]
    else:
        head = [f"📦 <b>{_short(s.get('ipa_name') or 'app.ipa', 100)}</b> · {_mb(s.get('ipa_size'))} MB",
                "<i>Couldn't read the app details — patching still works.</i>"]
    items = _addons(ctx)
    changes = _change_lines(o) or ["<i>None — the app will be repacked as is.</i>"]
    top = _notice_html(notice)
    foot = ["", "<i>Send tweaks any time, or tap 🚀 Start patching.</i>"] if items else []
    if top:
        # The notice gives way to the panel: whole lines past the room left are cut (never the
        # middle of a tag), and it is dropped when not even one line fits.
        bare = ulen("\n".join(head + ["", "<b>Add-ons</b> (00 of 00)", "", "<b>Changes</b>"] + changes + foot))
        room = TARGET_TEXT - bare - 2 - 600  # 600: the add-on lines keep at least this much
        cut = fit_lines(top.split("\n"), room) if room > 0 else []
        top = "\n".join(cut) if cut and not cut[0].startswith("<i>…and ") else ""

    def assemble(lines: list[str]) -> str:
        return "\n".join(([top, ""] if top else []) + head + [
            "", f"<b>Add-ons</b> ({_n_addons(ctx)} of {_lim(ctx.limits, 'max_files')})"] + lines + [
            "", "<b>Changes</b>"] + changes + foot)

    if items:
        lines = [f"• <code>{e(_mid(n, 60))}</code> — {k}" for n, k in items]
        lines = fit_lines(lines, TARGET_TEXT - ulen(assemble([])) - 1, max_lines=8)
    else:
        lines = ["<i>None yet — send .deb, .dylib, .zip or .cyan files here.</i>"]
    text = assemble(lines)
    if s.get("ipa") and not ctx.pending:
        start = _btn("🚀 Start patching", tag, "go")
    else:
        start = _btn("⏬ Receiving…", tag, "p:h")
    n_lib = len(_library(ctx))
    lib = [_btn(f"📚 Library ({n_lib})", tag, "p:b")] if n_lib else []
    kb = _kb([[_btn("⚙️ Options", tag, "p:o"), _btn("✏️ Name & icon", tag, "p:d")],
              [_btn(f"📎 Add-ons ({_n_addons(ctx)})", tag, "p:f"), _btn("🧪 Advanced", tag, "p:a")],
              lib, [start], [_btn("🗑 Discard", tag, "x")]])
    return text, kb


def _opts_view(ctx: Ctx, tag: str) -> tuple[str, InlineKeyboardMarkup]:
    o = _opts(ctx)
    watch = ("⌚ <i>This app has a Watch app — removing it avoids many install errors.</i>\n"
             if _info(ctx).get("has_watch") is True else "")
    text = (f"⚙️ <b>Options</b> · {_short(_display(ctx), 64)}\n\n"
            "Tap to turn on ✅ or off ▫️.\n"
            f"{watch}<blockquote expandable><b>Remove extensions</b> — strips every app extension\n"
            "<b>Remove encrypted extensions</b> — only the ones that can't be patched\n"
            "<b>Remove Watch app</b> — avoids many install errors\n"
            "<b>Fake-sign</b> — needed by some installers\n"
            "<b>Thin to arm64</b> — smaller and faster to patch; recommended with tweaks\n"
            "<b>No device limits</b> — removes UISupportedDevices\n"
            "<b>Documents</b> — shows the app in the Files app</blockquote>\n"
            "🎮 <b>Game</b>\n<blockquote expandable>"
            + "\n".join(f"<b>{e(_label_of(c))}</b> — {_GAME_HELP[c]}" for c in GAME_CODES)
            + "</blockquote>")
    rows = [[_toggle(tag, "e", o)]]
    if not o.get("remove_extensions"):
        rows.append([_toggle(tag, "g", o)])
    if has_tweaks(ctx.spec):
        rows += [[_toggle(tag, "w", o), _toggle(tag, "s", o)], [_toggle(tag, "q", o, THIN_HINT)]]
    else:
        rows += [[_toggle(tag, "w", o)], [_toggle(tag, "s", o), _toggle(tag, "q", o)]]
    rows += [[_toggle(tag, "u", o), _toggle(tag, "d", o)],
             [_toggle(tag, "p", o), _toggle(tag, "gm", o)], [_toggle(tag, "fs", o), _toggle(tag, "lg", o)],
             [_btn("⬅️ Back", tag, "p:h")]]
    return text, _kb(rows)


def _keys(n: Optional[int], is_set) -> str:
    if not is_set:
        return "none"
    return f"{n} keys" if isinstance(n, int) and not isinstance(n, bool) else "set"


def _adv(ctx: Ctx, tag: str) -> tuple[str, InlineKeyboardMarkup]:
    o, s = _opts(ctx), ctx.spec
    level = o.get("compress", opt.COMPRESS_DEFAULT)
    text = ("🧪 <b>Advanced</b>\n\n"
            f"<b>Compression</b>: {level} — <i>0 is fastest and largest, 9 is smallest and slowest.</i>\n"
            f"<b>Ignore encryption check</b>: {'on' if o.get('ignore_encrypted') else 'off'} — "
            "<i>the app won't launch if its binary really is encrypted.</i>\n"
            f"<b>Info.plist merge</b>: {_keys(ctx.plist_keys, s.get('plist'))}\n"
            f"<b>Entitlements</b>: {_keys(ctx.ent_keys, s.get('entitlements'))} — <i>applied when the "
            "app is signed; most sideloaders re-sign and may replace them.</i>")
    comp = []
    for c in opt.COMPRESS_CHOICES:
        label = f"{c} {_COMPRESS_NAMES.get(c, '')}".strip()
        comp.append(_btn(f"• {label} •" if c == level else label, tag, f"c:{c}"))
    rows = [comp, [_toggle(tag, "i", o)],
            [_btn("📄 Info.plist merge", tag, "u:l"), _btn("🔐 Entitlements", tag, "u:x")],
            [_btn("⬅️ Back", tag, "p:h")]]
    return text, _kb(rows)


def _details(ctx: Ctx, tag: str) -> tuple[str, InlineKeyboardMarkup]:
    o, info = _opts(ctx), _info(ctx)

    def line(label: str, key: str) -> str:
        now = info.get(key) or (_ipa_stem(ctx.spec) if key == "name" else None)
        shown = f"<code>{_short(now, 64)}</code>" if now else "<i>couldn't read</i>"
        ch = f" → <b>{_short(o[key], 160)}</b>" if key in o else ""
        return f"{label}: {shown}{ch}"

    text = "\n".join(["✏️ <b>Name &amp; icon</b>", "",
                      line("Name", "name"), line("Version", "version"),
                      line("Bundle ID", "bundle_id"), line("Min iOS", "min_os"),
                      f"Icon: {'<b>custom</b>' if ctx.spec.get('icon') else 'original'}", "",
                      "<i>Tap what you want to change.</i>"])
    rows = [[_btn("✏️ Name", tag, "v:n"), _btn("🔢 Version", tag, "v:v")],
            [_btn("🆔 Bundle ID", tag, "v:b"), _btn("📲 Min iOS", tag, "v:m")],
            [_btn("🖼 Icon", tag, "u:k")], [_btn("⬅️ Back", tag, "p:h")]]
    return text, _kb(rows)


_PROMPT_CODES = {"name": "n", "version": "v", "bundle_id": "b", "min_os": "m",
                 "icon": "k", "plist": "l", "entitlements": "x"}
_PROMPTS = {
    "n": ("app name", "Up to 64 characters."),
    "v": ("version", "Like 2.5.1 — letters, digits, dots and dashes, up to 32."),
    "b": ("bundle ID", "Like com.you.appname — or tap 🎲 Random suffix."),
    "m": ("Min iOS", "Like 14.0 or 15.4.1."),
    "k": ("icon", "Square — 1024×1024 looks best."),
    "l": ("Info.plist merge", "Up to 256 KB, with a dictionary at the top."),
    "x": ("entitlements", "Up to 256 KB."),
}
# code -> (title emoji, instruction)
_PROMPT_HOW = {
    "k": ("🖼", "Send the image — as a photo or a .png/.jpg file."),
    "l": ("📄", "Send the .plist file."),
    "x": ("🔐", "Send the .entitlements file."),
}
_TYPE_IT = ("✏️", "Type the new value and send it.")
BUNDLE_WARNING = ("A new ID installs next to the original. iCloud, Game Center and saved progress tied "
                  "to the old ID won't carry over.")
_SUFFIX_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"


def random_bundle_id(original, choice=secrets.choice) -> Optional[str]:
    """'<original>.<6 random [a-z0-9]>', validated; None when the original is unknown or invalid.

    original is the app card's bundle ID (spec['info']['bundle_id']), not the current override,
    so pressing again replaces the suffix instead of stacking a new one.
    """
    base = opt.validate_value("bundle_id", original) if isinstance(original, str) else None
    if not base:
        return None
    suffix = "".join(choice(_SUFFIX_CHARS) for _ in range(6))
    return opt.validate_value("bundle_id", f"{base}.{suffix}")


def prompt_code(key) -> Optional[str]:
    """Normalise a prompt key (short code or long option key) to n v b m k l x."""
    if key in _PROMPTS:
        return key
    return _PROMPT_CODES.get(key) if isinstance(key, str) else None


RENAME_RULE = ("2–20 characters: lowercase letters, digits or _, starting with a letter. "
               "Not one of the bot's own commands, and not one another item already uses.")


def _rename_prompt(ctx: Ctx, tag: str, lib_id, error) -> tuple[str, InlineKeyboardMarkup]:
    """The rename prompt of library item lib_id (a stale or junk id says the item is gone)."""
    it = next((x for x in _library(ctx) if x["id"] == lib_id), None) if isinstance(lib_id, str) else None
    lines = ["✏️ <b>Rename a command</b>"]
    if error:
        lines.append(_notice_html(error))
    if it is None:
        lines += ["", "<i>That item is no longer in your library.</i>"]
    else:
        c = item_cmd(it)
        now = f"<code>/{c}</code>" if c else "<i>none yet</i>"
        lines += [f"📦 <code>{e(_mid(it.get('name') or 'file', 60))}</code>", f"Now: {now}", "",
                  "Send the new command name.", f"<i>{e(RENAME_RULE)}</i>"]
    return "\n".join(lines), _kb([[_btn("⬅️ Back", tag, "p:b")]])


def _prompt(ctx: Ctx, tag: str, key, error) -> tuple[str, InlineKeyboardMarkup]:
    code = prompt_code(key) or "n"
    label, rule = _PROMPTS[code]
    o, s, info = _opts(ctx), ctx.spec, _info(ctx)
    if code in opt.VALUE_CODES:
        k = opt.VALUE_CODES[code]
        current = o.get(k) or info.get(k) or (_ipa_stem(s) if k == "name" else None)
        is_set = k in o
    elif code == "k":
        current, is_set = ("custom" if s.get("icon") else "original"), bool(s.get("icon"))
    elif code == "l":
        current, is_set = _keys(ctx.plist_keys, s.get("plist")), bool(s.get("plist"))
    else:
        current, is_set = _keys(ctx.ent_keys, s.get("entitlements")), bool(s.get("entitlements"))
    emoji, how = _PROMPT_HOW.get(code, _TYPE_IT)
    lines = [f"{emoji} <b>New {e(label)}</b>"]
    if error:
        lines.append(_notice_html(error))
    now = f"<code>{_short(current, 160)}</code>" if current else "<i>couldn't read</i>"
    lines += [f"Now: {now}", "", e(how), f"<i>{e(rule)}</i>"]
    rows = []
    if code == "b":
        lines.append(f"⚠️ <i>{e(BUNDLE_WARNING)}</i>")
        rows.append([_btn("🎲 Random suffix", tag, "rb")])
    if is_set:
        rows.append([_btn("↩️ Use original", tag, f"clr:{code}")])
    rows.append([_btn("⬅️ Back", tag, "p:a" if code in "lx" else "p:d")])
    return "\n".join(lines), _kb(rows)


def _files(ctx: Ctx, tag: str) -> tuple[str, InlineKeyboardMarkup]:
    s = ctx.spec
    sizes = ctx.file_sizes if isinstance(ctx.file_sizes, dict) else {}
    items = _addons(ctx)
    head = f"📎 <b>Add-ons</b> ({_n_addons(ctx)} of {_lim(ctx.limits, 'max_files')})"
    foot = "<i>Tap 🗑 to remove a file, 💾 to keep it in your library for later jobs.</i>"
    if items:
        lines = [f"{i}. <code>{e(_mid(n, 60))}</code> — {k} · {_size(sizes.get(n))}"
                 for i, (n, k) in enumerate(items, 1)]
        lines = fit_lines(lines, TARGET_TEXT - ulen(head) - ulen(foot) - 4)
        text = "\n".join([head, ""] + lines + ["", foot])
    else:
        text = f"{head}\n\n<i>Nothing added yet.</i>"
    rows = []
    for i, name in enumerate(_strs(s.get("files")) + _strs(s.get("cyan"))):
        rows.append([_btn(f"🗑 {_mid(name, 20)} · {_size(sizes.get(name))}", tag, f"rm:{i}:{h4(name)}"),
                     _btn("💾", tag, f"sv:{i}:{h4(name)}")])
    if s.get("icon"):
        rows.append([_btn("🗑 Icon", tag, "clr:k")])
    if s.get("plist"):
        rows.append([_btn("🗑 Info.plist merge", tag, "clr:l")])
    if s.get("entitlements"):
        rows.append([_btn("🗑 Entitlements", tag, "clr:x")])
    rows.append([_btn("⬅️ Back", tag, "p:h")])
    return text, _kb(rows)


def _cmd_html(it) -> str:
    """'<b>/igg</b> ' for an item with a well-formed command, else '' (ctx.library is untrusted)."""
    c = item_cmd(it)
    return f"<b>/{c}</b> " if c else ""


def _library_view(ctx: Ctx, tag: str) -> tuple[str, InlineKeyboardMarkup]:
    items = _library(ctx)
    head = f"📚 <b>Your library</b> ({len(items)} of {MAX_LIBRARY})"
    foot = ("<i>Tap ➕ to add one to this job, ✏️ to rename its command, 🗑 to forget it "
            "(the job keeps its copy). Reply to an .ipa with the commands to patch it in one go.</i>")
    rows = []
    if items:
        lines = [f"{i}. {_cmd_html(it)}<code>{e(_mid(it.get('name') or 'file', 60))}</code> — "
                 f"{_short(it.get('kind') or 'file', 32)} · {_size(it.get('size'))}"
                 for i, it in enumerate(items, 1)]
        lines = fit_lines(lines, TARGET_TEXT - ulen(head) - ulen(foot) - 4)
        text = "\n".join([head, ""] + lines + ["", foot])
        for it in items:
            rows.append([_btn(f"➕ {_mid(it.get('name') or 'file', 20)}", tag, f"lb:{it['id']}"),
                         _btn("✏️", tag, f"lc:{it['id']}"), _btn("🗑", tag, f"lr:{it['id']}")])
    else:
        text = f"{head}\n\n<i>Nothing saved yet — tap 💾 next to an add-on to keep it.</i>"
    rows.append([_btn("⬅️ Back", tag, "p:h")])
    return text, _kb(rows)


def again_kb(tag: str) -> InlineKeyboardMarkup:
    """The 🔁 Patch again button of a finished (or cancelled after Start) job."""
    return _kb([[_btn("🔁 Patch again", tag, "ra")]])


def _cancel_kb(tag: str) -> InlineKeyboardMarkup:
    return _kb([[_btn("🛑 Cancel job", tag, "k")]])


def _started(ctx: Ctx) -> Optional[float]:
    return _num((ctx.status or {}).get("started"))


def _elapsed(ctx: Ctx) -> Optional[float]:
    st, fin = _started(ctx), _num((ctx.status or {}).get("finished"))
    return fin - st if st is not None and fin is not None else None


def _log_lines(status: dict) -> list[str]:
    log = (status or {}).get("log")
    return [clip(x, 300) for x in log if isinstance(x, str)] if isinstance(log, list) else []


_FAILED_PHRASES = {
    "too_big": "the unpacked app went over the disk limit",
    "encrypted": "the app is still encrypted",
    "restarted": "the server restarted during this job",
    "oom": "ran out of memory",
    "nothing_injected": "no tweak could be injected",
    "failed": "this app couldn't be patched",
}


def _failed(ctx: Ctx) -> str:
    st = ctx.status or {}
    reason = st.get("reason")
    log = _log_lines(st)
    if reason == "rejected":  # no Patch again button: the same file would only be rejected again
        foot = "<i>Files deleted. Send the .ipa again to retry.</i>"
        why = " ".join(log) or st.get("error") or "unknown reason"
        return ("🚫 <b>Stopped before patching</b> — a file didn't pass the safety checks.\n"
                f"<code>{e(clip(why, 600))}</code>\n\n💡 {hint(reason)}\n{foot}")
    if reason == "timeout":
        phrase = e(f"took longer than {_lim(ctx.limits, 'timeout_min')} min")
    elif reason in _FAILED_PHRASES:
        phrase = e(_FAILED_PHRASES[reason])
    else:
        phrase = e(clip(st.get("error") or "unknown error", 300))
    foot = "<i>Files deleted. Tap 🔁 Patch again to retry, or send the .ipa again.</i>"
    head = f"❌ <b>Patching failed</b> — {phrase}"
    tip = hint(reason)
    if tip.rstrip(".").lower() not in foot.lower():  # only when it adds something new
        head += f"\n\n💡 {tip}"
    if not log:
        return f"{head}\n{foot}"
    wrap = ("<blockquote expandable>", "</blockquote>")
    budget = TARGET_TEXT - ulen(head) - ulen(foot) - ulen(wrap[0]) - ulen(wrap[1]) - 2
    kept = fit_lines([e(x) for x in log], budget, keep="end")
    if not kept:
        return f"{head}\n{foot}"
    return f"{head}\n{wrap[0]}{chr(10).join(kept)}{wrap[1]}\n{foot}"


STAGES = ("check", "unpack", "patch", "pack")


_MAX_DONE = 100000


def _progress(status) -> dict:
    """The worker's status['progress'], whitelisted: pct (int 0..100), done (int > 0), item (raw str)."""
    p = (status or {}).get("progress") if isinstance(status, dict) else None
    if not isinstance(p, dict):
        return {}
    out: dict = {}
    pct = _int(p.get("pct"), 0, 100)
    if pct is not None:
        out["pct"] = pct
    done = _int(p.get("done"), 1, _MAX_DONE)
    if done is not None:
        out["done"] = done
        item = p.get("item")
        if isinstance(item, str):
            item = _mid(item, 40).strip()
            if item:
                out["item"] = item
    return out


def _stage_lines(ctx: Ctx) -> list[str]:
    """Checklist for the running view; empty unless status['stage'] is one of STAGES.

    The current stage shows the worker's progress: a bar for unpack and pack, a running
    count and the latest item for patch (the total is unknown: a .deb can hold many).
    Unpack shows 100% once passed.
    """
    stage = (ctx.status or {}).get("stage")
    if not isinstance(stage, str) or stage not in STAGES:
        return []
    n = _n_addons(ctx)
    level = _opts(ctx).get("compress", opt.COMPRESS_DEFAULT)
    labels = ["Checking files", "Unpacking",
              f"Injecting {_n(n, 'add-on')}" if n else "Applying changes",
              f"Packing (compression {e(level)})"]
    cur = STAGES.index(stage)
    prog = _progress(ctx.status)
    if cur > 1:
        labels[1] += " — 100%"
    if stage in ("unpack", "pack") and "pct" in prog:
        labels[cur] += f" — {bar(prog['pct'])}"
    elif stage == "patch" and "done" in prog:
        labels[2] = f"Injecting — {prog['done']} done"
        if "item" in prog:
            labels[2] += f" · latest: {e(prog['item'])}"
    marks = ["✅" if i < cur else "▶️" if i == cur else "▫️" for i in range(len(STAGES))]
    return [f"{m} {label}" for m, label in zip(marks, labels)]


def _download(ctx: Ctx) -> Optional[tuple[int, int]]:
    """(got, total) bytes from ctx.download when valid (total > 0), got clamped to total."""
    d = ctx.download
    if not isinstance(d, dict):
        return None
    total = _int(d.get("total"), 1, 1 << 50)
    got = _int(d.get("got"), 0, 1 << 60)
    if total is None or got is None:
        return None
    return min(got, total), total


def render(view: View, ctx: Ctx) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    """Text and keyboard for one view. The keyboard is None where the panel has none."""
    tag = tag_of(ctx.job_id)
    name = view.name
    if not isinstance(ctx.spec, dict):
        ctx.spec = {}
    if not isinstance(ctx.status, dict):
        ctx.status = {}
    kb: Optional[InlineKeyboardMarkup] = None
    st = ctx.status
    if name == "home":
        return _home(ctx, tag, view.notice)
    if name == "opts":
        text, kb = _opts_view(ctx, tag)
    elif name == "adv":
        text, kb = _adv(ctx, tag)
    elif name == "details":
        text, kb = _details(ctx, tag)
    elif name == "files":
        text, kb = _files(ctx, tag)
    elif name == "library":
        text, kb = _library_view(ctx, tag)
    elif name == "prompt":
        text, kb = _prompt(ctx, tag, view.prompt_key, view.error)
    elif name == "rename":
        text, kb = _rename_prompt(ctx, tag, view.prompt_key, view.error)
    elif name == "discard":
        n = _n_addons(ctx)
        also = f" and {_n(n, 'add-on')}" if n else ""
        text = ("🗑 <b>Discard this job?</b>\n\n"
                f"<code>{_short(ctx.spec.get('ipa_name') or 'app.ipa', 100)}</code>{also} "
                "will be deleted. This can't be undone.")
        kb = _kb([[_btn("🗑 Yes, discard", tag, "x!"), _btn("↩️ Keep", tag, "p:h")]])
    elif name == "again":  # Patch again while this (staging) job holds add-ons: confirm replacing it
        n = _n_addons(ctx)
        also = f" and {_n(n, 'add-on')}" if n else ""
        text = ("🔁 <b>Patch your last app again?</b>\n\n"
                f"This job (<code>{_short(ctx.spec.get('ipa_name') or 'app.ipa', 100)}</code>{also}) "
                "will be replaced by the app, tweaks and options of your last job.")
        kb = _kb([[_btn("🔁 Yes, replace", tag, "ra!"), _btn("↩️ Keep", tag, "p:h")]])
    elif name == "receiving":
        head = f"📥 <b>Receiving</b> <code>{_short(ctx.spec.get('ipa_name') or 'app.ipa', 100)}</code>"
        dl = _download(ctx)
        if dl:
            got, total = dl
            text = f"{head}\n{bar(got * 100 // total)} · {_mb(got)} of {_mb(total)} MB"
        else:
            text = f"{head}\n<i>{_mb(ctx.spec.get('ipa_size'))} MB — large apps take a moment.</i>"
    elif name == "queued":
        if int(ctx.queue_pos) == 1:
            where = "⏳ <b>Next up</b> — starting in a moment"
        else:
            where = f"⏳ <b>Queued</b> — position {int(ctx.queue_pos)} of {int(ctx.queue_total)}"
        text = (f"{where}\n"
                f"📦 {_short(_display(ctx), 64)} · {_n(_n_addons(ctx), 'add-on')} · "
                f"{_n(len(_change_plain(_opts(ctx))), 'change')}\n\n"
                "<i>I'll update this message as it moves.</i>")
        kb = _cancel_kb(tag)
    elif name == "running":
        started = _started(ctx)
        el = _clock(ctx.now - started) if started is not None and _num(ctx.now) is not None else "0:00"
        steps = _stage_lines(ctx)
        text = "\n".join([f"🛠 <b>Patching</b> {_short(_display(ctx), 64)}"]
                         + ([""] + steps if steps else [])
                         + ["", f"⏱ {el} · max {_lim(ctx.limits, 'timeout_min')} min", "",
                            "<i>You can leave — the app will arrive here.</i>"])
        kb = _cancel_kb(tag)
    elif name == "kill":
        text = "🛑 <b>Stop this job?</b>\nPatching stops and all files are deleted."
        kb = _kb([[_btn("🛑 Yes, stop and delete", tag, "k!"), _btn("⬅️ Keep going", tag, "p:q")]])
    elif name == "cancelling":
        text = "⏳ <b>Stopping…</b> <i>deleting this job's files.</i>"
    elif name == "uploading":
        head = f"📤 <b>Sending</b> <code>{e(out_name(ctx.spec))}</code> · {_mb(st.get('size'))} MB"
        up, now = _finite(ctx.upload_started), _finite(ctx.now)
        if up is not None and now is not None:
            text = f"{head}\n⏱ {_clock(now - up)}"
        else:
            text = f"{head}\n<i>Big apps can take a minute.</i>"
    elif name == "done":
        el = _elapsed(ctx)
        took = f" in {_dur(el)}" if el is not None else ""
        text = (f"✅ <b>Done</b>{took}\n"
                f"📦 <code>{e(out_name(ctx.spec))}</code> · {_mb(st.get('size'))} MB — it's right below.")
        kb = again_kb(tag)
    elif name == "failed":
        text = _failed(ctx)
        if st.get("reason") != "rejected":  # a rejected file would only be rejected again
            kb = again_kb(tag)
    elif name == "cancelled":
        text = "🛑 <b>Cancelled</b> — all files for this job were deleted."
        if st.get("state") in ("queued", "running", "cancelled"):  # cancelled after Start: its recipe
            kb = again_kb(tag)  # is the latest, so Patch again stays one tap away (a discard has none)
    else:
        raise ValueError(f"unknown view {name!r}")
    top = _notice_html(view.notice)
    if top and ulen(top) + 2 + ulen(text) <= MAX_TEXT:  # the notice is dropped rather than overflow
        text = f"{top}\n\n{text}"
    return text, kb


# ---------- caption, hints, notices and other copy ----------

def caption(ctx: Ctx) -> str:
    """Caption of the patched .ipa, at most 1024 characters."""
    o, info, s, st = _opts(ctx), _info(ctx), ctx.spec or {}, ctx.status or {}
    head = f"✅ <b>{_short(_display(ctx), 64)}</b>"
    version = o.get("version") or info.get("version")
    if version:
        head += f" <code>{_short(version, 64)}</code>"
    bundle = o.get("bundle_id") or info.get("bundle_id")
    if bundle:
        head += f"\n<code>{_short(bundle, 160)}</code>"
    el = _elapsed(ctx)
    head += f"\n{_mb(s.get('ipa_size'))} MB → {_mb(st.get('size'))} MB"
    if el is not None:
        head += f" · ⏱ {_dur(el)}"
    names = ", ".join(n for n, _ in _addons(ctx)) or "none"
    changes = ", ".join(_change_plain(o)) or "none"
    pre, mid, post = "\n<blockquote expandable><b>Add-ons</b>: ", "\n<b>Changes</b>: ", "</blockquote>"
    room = MAX_CAPTION - ulen(head) - ulen(pre) - ulen(mid) - ulen(post)
    if room >= 40:
        b_ch = min(ulen(e(changes)), room // 2)
        b_names = room - b_ch
        n_html, c_html = e(clip(names, b_names)), e(clip(changes, b_ch))
        # give the unused part of the names budget back to the changes
        c_html = e(clip(changes, room - ulen(n_html)))
        text = f"{head}{pre}{n_html}{mid}{c_html}{post}"
        if ulen(text) <= MAX_CAPTION:
            return text
    return head if ulen(head) <= MAX_CAPTION else f"✅ <b>{_short(_display(ctx), 64)}</b>"


_HINTS = {
    "encrypted": "The main binary is encrypted. Send a decrypted .ipa, or turn on "
                 "<i>Ignore encryption check</i> in 🧪 Advanced.",
    "timeout": "Try <i>Thin to arm64</i> or <i>Compression 1</i>, or remove some add-ons.",
    "too_big": "The app is too big once unpacked. Remove extensions or the Watch app.",
    "rejected": "Check the file named above: zip the .framework / .appex / .bundle folders themselves, "
                "re-create .cyan files with cgen, and keep plists as dictionaries under 256 KB.",
    "restarted": "Send the .ipa again.",
    "oom": "Try <i>Thin to arm64</i>, <i>Remove extensions</i>, or a smaller app.",
    "nothing_injected": "The tweak couldn't be unpacked, or it holds nothing that can be injected "
                        "into an app. Jailbreak-only tweaks (ones that need Substrate or a jailbreak "
                        "to install) usually don't work sideloaded: look for a version made for "
                        "sideloading or non-jailbroken devices.",
}
_DEFAULT_HINT = "A tweak may not match this app version. Try again with fewer add-ons."


def hint(reason) -> str:
    """HTML hint for a worker reason code (ok, timeout, too_big, rejected, encrypted, oom, ...)."""
    return _HINTS.get(reason, _DEFAULT_HINT) if isinstance(reason, str) else _DEFAULT_HINT


_ADDED_WHAT = {"l": "Info.plist merge", "plist": "Info.plist merge",
               "x": "Entitlements", "entitlements": "Entitlements"}


def _limit_text(limit) -> str:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return "?"
    return f"{_mb(limit)} MB" if limit >= MB else f"{max(limit, 0) // 1024} KB"


def _names(x) -> list:
    if isinstance(x, str):
        return [x]
    return list(x) if isinstance(x, (list, tuple)) else []


def _cmds_html(names, show: int = 8) -> str:
    """'<code>/igg</code> <code>/thin</code>' for typed (untrusted) command names, capped and escaped."""
    names = [str(c) for c in _names(names) if c is not None and str(c).strip()]
    shown = " ".join(f"<code>/{e(clip(_clean(c).strip().lstrip('/'), 32))}</code>" for c in names[:show])
    more = f" and {len(names) - show} more" if len(names) > show else ""
    return (shown or "<code>/?</code>") + more


def notice(kind: str, /, **kw) -> Html:
    """One-time panel notice (safe HTML; every value is escaped here).

    added/replaced: name=, kind=, size= (bytes)  or  what='l'|'x', keys=n
    refused_type: name=   icon_hint   too_big: name=, size= (bytes), limit= (bytes)
    dup: name=   limit: max_files=   recv_failed: name=   queue_full
    invalid: input=, reason=   low_disk: free_gb=
    again (Patch again loaded)   again_fetching: n=, total= (the add-on being fetched, of all)
    again_missing: names= (list of file names that couldn't be fetched)
    saved: name=, replaced= (bool: an item with the same name was replaced)
    lib_dup: name=   lib_removed: name=   lib_full: max_items=   lib_failed: name=
    cmd_bad / cmd_reserved / cmd_taken: input= (the typed name; rename prompt errors)
    cmd_renamed: cmd=, name= (the item's file name)
    cmd_applied / cmd_starting / cmd_unknown / cmd_failed: cmds= or names= (command names, with or
    without '/')   cmd_no_bundle (/randomid without a bundle ID)
    cmd_alone: names= (/start, /cancel ... named inside a command message)
    cmd_not_started (a command message that would have started did not; after the other notices)
    cmd_waiting (a starting command message waits for files)   cmd_still_receiving (it gave up)
    saved: cmd= (the item's command, shown with the how-to)   more: n= ('…and n more')
    """
    name = _short(kw.get("name") or "file", 100)
    if kind in ("added", "replaced"):
        verb = "Added" if kind == "added" else "Replaced"
        what = _ADDED_WHAT.get(kw.get("what"))
        if what:
            keys = kw.get("keys")
            keys_s = f" · {int(keys)} keys" if isinstance(keys, int) and not isinstance(keys, bool) else ""
            return Html(f"✅ <i>{verb}</i> <b>{what}</b>{keys_s}")
        return Html(f"✅ <i>{verb}</i> <code>{name}</code> · {_short(kw.get('kind') or 'file', 32)} · "
                    f"{_size(kw.get('size'))}")
    if kind == "refused_type":
        return Html(f"⚠️ <i>I can't use</i> <code>{name}</code> — <i>send .deb, .dylib, .zip, .cyan, "
                    ".plist or .entitlements.</i>")
    if kind == "icon_hint":
        return Html("🖼 <i>To change the icon, tap</i> ✏️ <b>Name &amp; icon</b> → 🖼 <b>Icon</b> "
                    "<i>first, then send the image.</i>")
    if kind == "too_big":
        return Html(f"📏 <b>Too big</b>: <code>{name}</code> is {_mb(kw.get('size'))} MB — the limit is "
                    f"{_limit_text(kw.get('limit'))} per file.\n<i>Try a thinned or smaller build.</i>")
    if kind == "dup":
        return Html(f"⚠️ <i>Already added:</i> <code>{name}</code>")
    if kind == "limit":
        return Html(f"⚠️ <i>That's the limit — {e(kw.get('max_files'))} add-ons per job.</i>")
    if kind == "recv_failed":
        return Html(f"⚠️ <i>Couldn't receive</i> <code>{name}</code> — <i>please send it again.</i>")
    if kind == "queue_full":
        return Html("🚦 <i>The queue is full — your setup is kept.</i>")
    if kind == "invalid":
        return Html(f"⚠️ <i>“{e(clip(kw.get('input') or '', 40))}” won't work: "
                    f"{e(clip(kw.get('reason') or 'it is not valid', 200))}.</i>")
    if kind == "low_disk":
        return Html(f"💽 <b>The server is low on disk space</b> ({e(kw.get('free_gb'))} GB free), so I'm "
                    "not taking new files right now.\n<i>Old jobs are cleaned up automatically — try "
                    "again in a few minutes.</i>")
    if kind == "again":
        return Html("🔁 <i>Same setup as last time — add, remove or swap tweaks, then tap Start.</i>")
    if kind == "again_fetching":
        return Html(f"🔁 <i>Fetching your add-ons again ({e(kw.get('n'))} of {e(kw.get('total'))})…</i>")
    if kind == "again_missing":
        names = kw.get("names")
        if isinstance(names, str):
            names = [names]
        names = list(names) if isinstance(names, (list, tuple)) else []
        shown = ", ".join(f"<code>{_short(n or 'file', 60)}</code>" for n in names[:5]) or "<code>a file</code>"
        more = f" and {len(names) - 5} more" if len(names) > 5 else ""
        it = "them" if len(names) > 1 else "it"
        return Html(f"⚠️ <i>Couldn't fetch again:</i> {shown}{more} — <i>send {it} again if you need {it}.</i>")
    if kind == "saved":
        older = " <i>(replaced the older one)</i>" if kw.get("replaced") is True else ""
        cmd = kw.get("cmd")
        use = (f" — <i>reply to an .ipa with</i> {_cmds_html([cmd], show=1)}"
               if cmds.is_valid(cmd) and cmd not in cmds.RESERVED else "")
        return Html(f"💾 <i>Saved</i> <code>{name}</code> <i>to your library</i>{older}{use}")
    if kind == "more":
        return Html(f"<i>…and {e(kw.get('n'))} more</i>")
    if kind == "lib_dup":
        return Html(f"💾 <i>Already in your library:</i> <code>{name}</code>")
    if kind == "lib_removed":
        return Html(f"🗑 <i>Removed</i> <code>{name}</code> <i>from your library</i>")
    if kind == "lib_full":
        return Html(f"⚠️ <i>Your library is full — {e(kw.get('max_items') or MAX_LIBRARY)} items. "
                    "Remove one in</i> 📚 <b>Library</b> <i>first.</i>")
    if kind == "lib_failed":
        return Html(f"⚠️ <i>Couldn't fetch</i> <code>{name}</code> <i>from your library — send it "
                    "again.</i>")
    if kind in ("cmd_bad", "cmd_reserved", "cmd_taken"):
        if kind == "cmd_bad":
            typed = f"<code>{e(clip(_clean(kw.get('input') or '').strip(), 40))}</code>"
            return Html(f"⚠️ {typed} <i>won't work: use 2–20 characters — lowercase letters, digits "
                        "or _, starting with a letter (like</i> <code>igg</code><i>).</i>")
        typed = _cmds_html([kw.get("input")], show=1)  # '/name' as a command
        if kind == "cmd_reserved":
            return Html(f"⚠️ {typed} <i>is one of the bot's own commands — pick another name.</i>")
        return Html(f"⚠️ {typed} <i>is already used by another item in your library — pick another "
                    "name.</i>")
    if kind == "cmd_renamed":
        return Html(f"✏️ <i>Renamed:</i> {_cmds_html([kw.get('cmd')])} <i>now adds</i> <code>{name}</code>")
    cmd_list = _cmds_html(kw.get("cmds", kw.get("names")))
    if kind == "cmd_applied":
        return Html(f"✅ <i>Applied</i> {cmd_list} <i>to your current job.</i>")
    if kind == "cmd_starting":
        return Html(f"🚀 <i>Starting with</i> {cmd_list}<i>…</i>")
    if kind == "cmd_unknown":
        return Html(f"⚠️ <i>I don't know</i> {cmd_list} — <i>send /library to see your commands.</i>")
    if kind == "cmd_failed":
        return Html(f"⚠️ <i>Couldn't fetch</i> {cmd_list} <i>from your library — send the file again.</i>")
    if kind == "cmd_no_bundle":
        return Html("⚠️ <code>/randomid</code><i>: couldn't read the app's bundle ID — set one in</i> "
                    "✏️ <b>Name &amp; icon</b> <i>instead.</i>")
    if kind == "cmd_alone":
        return Html(f"⚠️ {cmd_list} <i>only works on its own — send it in a message by itself.</i>")
    if kind == "cmd_not_started":
        return Html("⏸ <i>Not started — fix the above, then tap</i> <b>🚀 Start patching</b><i>.</i>")
    if kind == "cmd_waiting":
        return Html("⏬ <i>Starting as soon as everything has arrived…</i>")
    if kind == "cmd_still_receiving":
        return Html("⏬ <i>Still receiving — tap</i> <b>🚀 Start patching</b> <i>when it's ready.</i>")
    raise ValueError(f"unknown notice {kind!r}")


HOWTO = "↩️ Reply to an .ipa with /igg /thin — combine as many as you like."


def howto(example=None) -> str:
    """The one-line how-to (HTML), with the user's own first command in place of /igg when given."""
    if cmds.is_valid(example) and example not in cmds.RESERVED:
        return e(HOWTO.replace("/igg", f"/{example}", 1))
    return e(HOWTO)


def library_listing(library) -> str:
    """The /library reply (HTML, no keyboard): the owner's library commands, the option commands and
    the how-to. library: the same item dicts as Ctx.library; file ids are never read."""
    items = _library(Ctx(library=library if isinstance(library, list) else []))
    head = f"📚 <b>Your commands</b> ({len(items)} of {MAX_LIBRARY} library items)"
    if items:
        lib = []
        for it in items:
            c = item_cmd(it)
            what = (f"<code>{e(_mid(it.get('name') or 'file', 60))}</code> — "
                    f"{_short(it.get('kind') or 'file', 32)} · {_size(it.get('size'))}")
            lib.append(f"/{c} — {what}" if c else f"<i>(no command)</i> {what}")
    else:
        lib = ["<i>Nothing saved yet — tap 💾 next to an add-on on the panel to keep it here.</i>"]
    opts = ["⚙️ <b>Options</b>"] + [f"/{name} — {e(label)}" for name, (_, label) in cmds.OPTION_COMMANDS.items()]
    first = next((item_cmd(it) for it in items if item_cmd(it)), None)
    foot = [howto(first),
            "<i>With a job open, send them without replying; add /go to start it. "
            "Tap ✏️ in 📚 Library to rename a command.</i>"]
    fixed = ulen(head) + sum(ulen(x) + 1 for x in opts + foot) + 6
    lib = fit_lines(lib, TARGET_TEXT - fixed)
    return "\n".join([head, ""] + lib + [""] + opts + [""] + foot)



def _mb_or_gb(mb: int) -> str:
    """'512 MB', '1.5 GB', '4 GB'; rounded down, so 2000 MB is '1.9 GB', never more than the limit."""
    if mb < 1024:
        return f"{mb} MB"
    tenths = mb * 10 // 1024
    return (f"{tenths // 10}" if tenths % 10 == 0 else f"{tenths / 10:.1f}") + " GB"


def welcome(limits: dict) -> str:
    L = {k: _lim(limits, k) for k in _LIMIT_DEFAULTS}
    return ("👋 <b>ipabot</b> — your private iOS app patcher\n\n"
            "<b>How it works</b>\n"
            "1️⃣ Send an <code>.ipa</code>\n"
            "2️⃣ Add tweaks if you like: <code>.deb</code> · <code>.dylib</code> · <code>.zip</code> · "
            "<code>.cyan</code>\n"
            "3️⃣ Pick options on the panel and tap <b>🚀 Start patching</b>\n\n"
            "↩️ Reply to an .ipa in this chat with a tweak to patch it again.\n"
            "🔁 Tap Patch again on a finished job to reuse its app, tweaks and options.\n\n"
            "/library — your saved tweaks as commands: reply to an .ipa with /igg /thin\n"
            "/status — bring your panel down here\n"
            "/cancel — stop and delete your job\n"
            "<blockquote expandable><b>Accepted files</b>\n"
            "<code>.zip</code> — .framework, .appex or .bundle folders at its top level\n"
            "<code>.cyan</code> — option files made with cgen\n"
            "<code>.plist</code> — keys merged into the app's Info.plist\n"
            "<code>.entitlements</code> — entitlements applied when signing\n\n"
            "<b>Limits</b>\n"
            f"Upload: {_mb_or_gb(L['max_upload_mb'])} per file\n"
            f"Unpacked app: {_mb_or_gb(L['max_unpacked_mb'])}\n"
            f"Time: {L['timeout_min']} min per job\n"
            f"Add-ons: {L['max_files']} per job\n"
            f"Queue: {L['max_queue']} jobs, one per user\n"
            f"Unused uploads are deleted after {L['ttl_min']} min</blockquote>\n"
            "<i>Only patch apps and tweaks you have the right to modify.</i>")


def status_idle(n: int, max_queue: int, free_gb) -> str:
    return ("💤 <b>Nothing in progress.</b> Send an <code>.ipa</code> to start.\n"
            f"<i>Queue: {e(n)}/{e(max_queue)} · Free disk: {e(free_gb)} GB</i>")


def refused_reply(name) -> str:
    """Reply (no panel yet) to a file type the bot can't use."""
    return (f"🤷 I can't use <code>{_short(name or 'file', 100)}</code>.\n"
            "Send an <code>.ipa</code> to start, then add <code>.deb</code> · <code>.dylib</code> · "
            "<code>.zip</code> · <code>.cyan</code> · <code>.plist</code> · <code>.entitlements</code>.")


def queue_full_alert(n: int, max_queue: int) -> str:
    """Plain-text callback alert (show_alert=True)."""
    return _plain(f"🚦 The queue is full ({n}/{max_queue}). Your setup is kept — tap Start again in a "
                  "few minutes.", 200)


# Fixed copy. *_ALERT / *_TOAST are plain text for answer(); the rest is HTML.
STALE_ALERT = "⌛ This panel is out of date. Send /status to get the current one."
AGAIN_STALE_ALERT = "⌛ Only the latest job can be patched again — send the .ipa"
AGAIN_RECEIVING_ALERT = "📥 Your .ipa is still arriving. Wait for it, or /cancel it first."
LIB_STALE_ALERT = "⌛ That item is no longer in your library."
LIB_SAVE_FAILED_ALERT = "⚠️ Couldn't save that to your library. Try again later."
LIB_NO_SOURCE_ALERT = "⚠️ Couldn't save that to your library — send the file again first."
LIB_UPDATE_FAILED_ALERT = "⚠️ Couldn't update your library. Try again later."
RB_UNKNOWN_ALERT = "Couldn't read the app's bundle ID — type one instead."
ALREADY_QUEUED_TOAST = "✅ Already queued"
ALREADY_RUNNING_TOAST = "🛠 Already patching — settings are locked."
NOTHING_TO_CANCEL = "🤷 Nothing to cancel."
SEND_IPA_FIRST = "📦 Send the <code>.ipa</code> first — then add tweaks to it."
ALREADY_BUSY = "⏳ You already have a job in progress. Wait for it, or /cancel it."
DONE_ABOVE = "✅ <b>Done</b> — your app is above."
UPLOAD_FAILED = ("⚠️ <b>Patched, but the file couldn't be sent.</b>\n"
                 "<i>It may be too big for Telegram — try Compression 9 (smaller file) or fewer add-ons.</i>")


def _safe_stem(s) -> str:
    """Letters and digits of any script (with their combining marks) and ._+- ; the rest -> '_'."""
    return "".join(ch if (ch.isalnum() or ch in "._+-" or unicodedata.category(ch) in ("Mn", "Mc"))
                   else "_" for ch in _clean(s)).strip("._")


def out_name(spec: dict) -> str:
    """'<override-name-or-ipa-stem>-patched.ipa', at most 100 characters.

    Unicode letters are kept; '/', '\\', control and bidi characters never survive.
    Falls back to the last part of the bundle ID, then to 'app'.
    """
    spec = spec if isinstance(spec, dict) else {}
    o = opt.clean_options(spec.get("options") or {})
    suffix = "-patched.ipa"
    stem = _safe_stem(o.get("name") or _ipa_stem(spec))
    if not stem:
        info = spec.get("info") if isinstance(spec.get("info"), dict) else {}
        stem = _safe_stem(str(info.get("bundle_id") or "").rsplit(".", 1)[-1])
    stem = stem[:100 - len(suffix)] or "app"
    return stem + suffix
