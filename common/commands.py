"""Reply commands: names for library items and presets, the fixed option commands, and the
message tokenizer.

Pure functions, stdlib only (the unit tests run without aiogram). A command message is a text made
only of '/name' tokens (each may carry '@botusername'); the bot maps each name to one of the
owner's own library items or presets, or to one of ipabot's existing options. Library and preset
commands share one namespace: a name is unique across both and never reserved. Nothing here names
a file id.
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

MAX_CMD = 20      # characters in a command name
MAX_TOKENS = 20   # command tokens in one message

# The bot's own commands. "go" starts the staging job (only inside a command message).
BASE_COMMANDS = ("start", "help", "status", "cancel", "library", "go")
# /admin opens the control panel (staff only): reserved so no library item or preset takes it, but
# not a base command, so a command message never tells a non-staff user that it exists.
STAFF_ONLY = ("admin",)

# Option commands, in display order: name -> (option key, label). "randomid" is not a toggle: it
# puts a random suffix on the app's own bundle id (the same as the Bundle ID prompt's button).
OPTION_COMMANDS: dict[str, tuple[str, str]] = {
    "thin": ("thin", "Thin to arm64"),
    "noext": ("remove_extensions", "Remove extensions"),
    "noenc": ("remove_encrypted", "Remove encrypted extensions only"),
    "nowatch": ("no_watch", "Remove watch app"),
    "fakesign": ("fakesign", "Fake-sign"),
    "nolimits": ("remove_supported_devices", "Remove device restrictions"),
    "docs": ("enable_documents", "Enable documents"),
    "120hz": ("promotion", "120 Hz (ProMotion)"),
    "gamemode": ("game_mode", "Game Mode"),
    "fullscreen": ("full_screen", "iPad full screen"),
    "noglass": ("no_liquid_glass", "Liquid Glass off"),
    "randomid": ("bundle_id", "Random bundle ID suffix"),
}
RANDOM_ID = "randomid"

RESERVED = frozenset(BASE_COMMANDS) | frozenset(STAFF_ONLY) | frozenset(OPTION_COMMANDS)

CMD_RE = re.compile(r"[a-z][a-z0-9_]{1,19}")
_TOKEN_RE = re.compile(r"/([A-Za-z0-9_]{1,64})(?:@([A-Za-z0-9_]{1,64}))?")

# Words that say nothing about which tweak it is (dropped from derived names, whole words only).
COMMON_WORDS = frozenset(["tweak", "iphoneos", "arm", "arm64", "arm64e", "jailed", "rootless",
                          "rootful", "deb", "dylib"])
_TLDS = frozenset(["com", "org", "net", "io", "me", "co", "dev", "app", "xyz", "de", "uk", "cn", "ru"])
_VERSION_RE = re.compile(r"v?\d+(?:(?:alpha|beta|rc|a|b)\d*)?")
_FALLBACK = "tweak"
PRESET_FALLBACK = "preset"


def _base(file_name: str) -> str:
    """The derived name before uniqueness: lowercase [a-z0-9] only, starting with a letter."""
    raw = str(file_name or "").strip()
    low = raw.lower()
    stem = re.sub(r"\.(deb|dylib|zip|cyan)$", "", low)
    if "igamegod" in stem or stem.startswith("com.gamegod.igg"):
        return "igg"
    # Debian file names are name_version_arch: then the name is the first part.
    parts = stem.split("_")
    if len(parts) > 1 and parts[0] and re.match(r"v?\d", parts[1]):
        stem = parts[0]
    labels = stem.split(".")
    if len(labels) >= 3 and labels[0] in _TLDS:  # reverse-DNS package id: its last label names it
        stem = next((lb for lb in reversed(labels) if lb and not _VERSION_RE.fullmatch(lb)), labels[-1])
    words = [w for w in re.split(r"[^a-z0-9]+", stem) if w]
    keep = [w for w in words if w not in COMMON_WORDS and not _VERSION_RE.fullmatch(w)]
    name = "".join(keep)
    name = re.sub(r"^[0-9]+", "", name)[:MAX_CMD]
    return name if CMD_RE.fullmatch(name) else _FALLBACK


def derive(file_name: str, taken: Iterable[str] = ()) -> str:
    """A command name for a library item saved from file_name: unique among taken, not reserved.

    'iGameGod.deb' and 'com.gamegod.igg_1.0_iphoneos-arm.deb' give 'igg'; versions, architectures
    and common words are dropped; when nothing is left the name is 'tweak'. Clashes get 2, 3, ...
    """
    return _unique(_base(file_name), taken)


def _unique(base: str, taken: Iterable[str]) -> str:
    used = {t for t in taken if isinstance(t, str)} | RESERVED
    if base not in used:
        return base
    n = 2
    while True:
        suffix = str(n)
        cand = base[:MAX_CMD - len(suffix)] + suffix
        if cand not in used:
            return cand
        n += 1


def derive_preset(name: str, taken: Iterable[str] = ()) -> str:
    """A command name for a preset called name: its letters and digits, lowercased and joined
    ('Free Fire' gives 'freefire'), unique among taken and not reserved; 'preset' when nothing
    usable is left. taken: the library's and the other presets' commands.
    """
    words = re.split(r"[^a-z0-9]+", str(name or "").lower())
    base = re.sub(r"^[0-9]+", "", "".join(w for w in words if w))[:MAX_CMD]
    if not CMD_RE.fullmatch(base):
        base = PRESET_FALLBACK
    return _unique(base, taken)


def is_valid(name) -> bool:
    return isinstance(name, str) and bool(CMD_RE.fullmatch(name))


def normalize(text) -> str:
    """A typed command name as it is checked: stripped, one leading '/' dropped, lowercased."""
    v = text.strip() if isinstance(text, str) else ""
    if v.startswith("/"):
        v = v[1:]
    return v.lower()


def check_rename(text, taken: Iterable[str]) -> tuple[Optional[str], Optional[str]]:
    """Validate a typed command name. taken: the names the other library items and presets use.

    Returns (name, None) when it can be used, else (None, 'bad' | 'reserved' | 'taken').
    """
    v = normalize(text)
    if not CMD_RE.fullmatch(v):
        return None, "bad"
    if v in RESERVED:
        return None, "reserved"
    if v in set(taken):
        return None, "taken"
    return v, None


def tokenize(text, bot_usernames: Iterable[str] | str | None = None) -> Optional[list[str]]:
    """The command names in a command message, lowercased, in order; None when text is not one.

    A command message is made only of '/name' or '/name@user' tokens separated by whitespace, at
    most MAX_TOKENS of them. With the bot's username(s), a token addressed to another bot means
    the text is not a command message for us (unknown usernames: any '@user' is accepted).
    """
    if not isinstance(text, str):
        return None
    if isinstance(bot_usernames, str):
        bot_usernames = [bot_usernames]
    mine = {u.lower() for u in bot_usernames or () if isinstance(u, str) and u}
    parts = text.split()
    if not parts or len(parts) > MAX_TOKENS:
        return None
    out = []
    for p in parts:
        m = _TOKEN_RE.fullmatch(p)
        if m is None:
            return None
        name, user = m.group(1).lower(), m.group(2)
        if user is not None and mine and user.lower() not in mine:
            return None
        out.append(name)
    return out


def option_key(name: str) -> Optional[str]:
    """The option key an option command sets, or None ('randomid' gives 'bundle_id')."""
    hit = OPTION_COMMANDS.get(name)
    return hit[0] if hit else None
