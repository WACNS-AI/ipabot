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

COMPRESS_DEFAULT = 6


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
    c = raw.get("compress")
    if isinstance(c, int) and not isinstance(c, bool) and 0 <= c <= 9:
        out["compress"] = c
    return out


def option_args(options: dict) -> list[str]:
    """Flags for already-cleaned options (values are passed as separate argv items)."""
    opts = clean_options(options)
    args: list[str] = []
    for key, (flag, _) in TOGGLES.items():
        if opts.get(key):
            args.append(flag)
    for key, (flag, _) in VALUES.items():
        if key in opts:
            args += [flag, opts[key]]
    args += ["-c", str(opts.get("compress", COMPRESS_DEFAULT))]
    return args


def describe(options: dict) -> str:
    opts = clean_options(options)
    lines = []
    for key, (_, label) in VALUES.items():
        if key in opts:
            lines.append(f"{label}: {opts[key]}")
    for key, (_, label) in TOGGLES.items():
        if opts.get(key):
            lines.append(label)
    return "\n".join(lines) if lines else "no changes selected"
