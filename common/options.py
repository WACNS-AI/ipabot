"""Patch options: validation and mapping to cyan's command-line flags.

Shared by the bot (to validate what the user types) and the worker (to validate
again and build the argument list). Flags come from cyan v1.4.4
(asdfzxcvbn/pyzule-rw @ 740d3716, cyan/__main__.py).
"""

from __future__ import annotations

import re
from typing import Optional

# Toggles: option key -> (cyan flag, button label)
TOGGLES: dict[str, tuple[str, str]] = {
    "remove_extensions": ("-e", "Remove extensions"),
    "remove_encrypted": ("-g", "Remove encrypted extensions only"),
    "no_watch": ("-w", "Remove watch app"),
    "fakesign": ("-s", "Fake-sign"),
    "thin": ("-q", "Thin to arm64"),
    "remove_supported_devices": ("-u", "Remove device restrictions"),
    "enable_documents": ("-d", "Enable documents"),
}

# Text values: option key -> (cyan flag, prompt label)
VALUES: dict[str, tuple[str, str]] = {
    "name": ("-n", "app name"),
    "version": ("-v", "version"),
    "bundle_id": ("-b", "bundle id"),
    "min_os": ("-m", "minimum iOS version"),
}

_PATTERNS = {
    # Display name: printable text, no control characters, must not look like a flag.
    "name": re.compile(r"^(?!-)[^\x00-\x1f\x7f]{1,64}$"),
    "version": re.compile(r"^[0-9A-Za-z][0-9A-Za-z.\-]{0,31}$"),
    "bundle_id": re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,154}$"),
    "min_os": re.compile(r"^[0-9]{1,2}(\.[0-9]{1,2}){0,2}$"),
}

# Advanced toggles: kept apart from TOGGLES so that worker.safety's .cyan
# allow-list (built from TOGGLES) never accepts them from a .cyan file.
ADVANCED_TOGGLES: dict[str, tuple[str, str]] = {
    "ignore_encrypted": ("--ignore-encrypted", "Ignore encryption check"),
}

# Info.plist keys set by one tap (game settings): option key -> (plist key, value, button label).
# Kept apart from TOGGLES, so the .cyan allow-list in worker.safety does not change. They are
# not cyan flags: the worker writes them into the one plist it passes to cyan with -l, and the
# user's own merge.plist wins over them key by key.
PLIST_TOGGLES: dict[str, tuple[str, bool, str]] = {
    "promotion": ("CADisableMinimumFrameDurationOnPhone", True, "120 Hz (ProMotion)"),
    "game_mode": ("GCSupportsGameMode", True, "Game Mode"),
    "full_screen": ("UIRequiresFullScreen", True, "iPad full screen"),
    "no_liquid_glass": ("UIDesignRequiresCompatibility", True, "Liquid Glass off"),
}

# Callback codes for PLIST_TOGGLES, in display order (also in SHORT, so "t" callbacks accept them).
PLIST_SHORT: dict[str, str] = {
    "p": "promotion",
    "gm": "game_mode",
    "fs": "full_screen",
    "lg": "no_liquid_glass",
}

# One-letter codes used in button callbacks (plus the PLIST_SHORT codes).
SHORT: dict[str, str] = {
    "e": "remove_extensions",
    "g": "remove_encrypted",
    "w": "no_watch",
    "s": "fakesign",
    "q": "thin",
    "u": "remove_supported_devices",
    "d": "enable_documents",
    "i": "ignore_encrypted",
    **PLIST_SHORT,
}

VALUE_CODES: dict[str, str] = {
    "n": "name",
    "v": "version",
    "b": "bundle_id",
    "m": "min_os",
}

# Labels for change_labels(), in display order.
_VALUE_LABELS: dict[str, str] = {
    "name": "Name",
    "version": "Version",
    "bundle_id": "Bundle ID",
    "min_os": "Min iOS",
}

COMPRESS_DEFAULT = 6
COMPRESS_CHOICES = (0, 1, 6, 9)


def validate_value(key: str, value: str) -> Optional[str]:
    """Return the cleaned value, or None if it is not acceptable."""
    if key not in _PATTERNS or not isinstance(value, str):
        return None
    value = value.strip()
    if key == "bundle_id" and (".." in value or value.endswith(".")):
        return None
    return value if _PATTERNS[key].match(value) else None


def clean_options(raw: dict) -> dict:
    """Keep only known options with valid values. Unknown keys are dropped."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key in TOGGLES:
        if raw.get(key) is True:
            out[key] = True
    for key in VALUES:
        if key in raw:
            v = validate_value(key, raw[key])
            if v is not None:
                out[key] = v
    if out.get("remove_extensions"):
        out.pop("remove_encrypted", None)  # -e already removes every extension
    if raw.get("ignore_encrypted") is True:
        out["ignore_encrypted"] = True
    for key in PLIST_TOGGLES:
        if raw.get(key) is True:
            out[key] = True
    c = raw.get("compress")
    if isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 9 and c != COMPRESS_DEFAULT:
        out["compress"] = c
    return out


def explain(key: str, value) -> Optional[str]:
    """A short reason why validate_value would refuse this value, or None if it is valid.

    For display only: validate_value stays the only gate.
    """
    if validate_value(key, value) is not None:
        return None
    v = value.strip() if isinstance(value, str) else ""
    if key == "name":
        if not v:
            return "it's empty"
        if v.startswith("-"):
            return "it can't start with a dash"
        if len(v) > 64:
            return "it's longer than 64 characters"
        return "it contains control characters"
    if key == "version":
        return ("use only letters, digits, dots and dashes, starting with a letter or "
                "digit (max 32)")
    if key == "bundle_id":
        if ".." in v or v.endswith("."):
            return "it can't contain '..' or end with a dot"
        return "use only letters, digits, dots and dashes (max 155)"
    if key == "min_os":
        return "use a version like 14.0 or 15.4.1"
    return "it isn't a known option"


def plist_keys(options: dict) -> dict:
    """Info.plist keys and values for the game settings that are on ({} when none is)."""
    opts = clean_options(options)
    return {pkey: value for key, (pkey, value, _) in PLIST_TOGGLES.items() if opts.get(key)}


def option_args(options: dict) -> list[str]:
    """Flags for already-cleaned options (values are passed as separate argv items).

    PLIST_TOGGLES add no flag here: the worker turns them into its -l plist (see plist_keys)."""
    opts = clean_options(options)
    args: list[str] = []
    for key, (flag, _) in TOGGLES.items():
        if opts.get(key):
            args.append(flag)
    for key, (flag, _) in VALUES.items():
        if key in opts:
            args += [flag, opts[key]]
    for key, (flag, _) in ADVANCED_TOGGLES.items():
        if opts.get(key):
            args.append(flag)
    args += ["-c", str(opts.get("compress", COMPRESS_DEFAULT))]
    return args


def change_labels(options: dict) -> list[str]:
    """Plain (unescaped) labels for the selected changes, in display order."""
    opts = clean_options(options)
    labels: list[str] = []
    for key, label in _VALUE_LABELS.items():
        if key in opts:
            labels.append(f"{label} \u2192 {opts[key]}")
    for key, (_, label) in TOGGLES.items():
        if opts.get(key):
            labels.append(label)
    for key, (_, _, label) in PLIST_TOGGLES.items():
        if opts.get(key):
            labels.append(label)
    if "compress" in opts:
        labels.append(f"Compression {opts['compress']}")
    for key, (_, label) in ADVANCED_TOGGLES.items():
        if opts.get(key):
            labels.append(label)
    return labels


def describe(options: dict) -> str:
    opts = clean_options(options)
    lines = []
    for key, (_, label) in VALUES.items():
        if key in opts:
            lines.append(f"{label}: {opts[key]}")
    for key, (_, label) in TOGGLES.items():
        if opts.get(key):
            lines.append(label)
    for key, (_, _, label) in PLIST_TOGGLES.items():
        if opts.get(key):
            lines.append(label)
    return "\n".join(lines) if lines else "no changes selected"
