"""Careful loading of untrusted property lists (stdlib only).

Shared by the bot (Info.plist, uploaded merge plists and entitlements) and the
worker (which checks the same files again before cyan sees them).
"""

from __future__ import annotations

import plistlib
import re

MAX_PLIST_BYTES = 256 * 1024

_BINARY_MAGIC = b"bplist00"
_XML_STARTS = (b"<?xml", b"<plist")
_DOCTYPE_SUBSET = re.compile(rb"<!DOCTYPE[^>]*\[", re.IGNORECASE)
_INVALID = "it isn't a valid plist"


class PlistError(ValueError):
    """str() is a short reason that is safe to show to the user."""


def _children(obj):
    if isinstance(obj, dict):
        return list(obj.values())
    if isinstance(obj, list):
        return list(obj)
    return None


def _weight(obj) -> int:
    if isinstance(obj, (str, bytes, bytearray)):
        return len(obj) + 1
    return 1


def _check_tree(root: dict, max_depth: int, max_weight: int) -> None:
    """Check keys, nesting depth, cycles and expanded size without recursion.

    A binary plist can reference one object many times (or even itself), so the
    walk remembers each container it has finished, and refuses cycles.
    """
    height: dict[int, int] = {}   # id -> height of a finished container
    size: dict[int, int] = {}     # id -> expanded weight of a finished container
    on_path: set[int] = set()
    # frame: [container, children, next index, max child height, weight so far]
    stack: list[list] = []

    def push(obj) -> None:
        if isinstance(obj, dict):
            for k in obj:
                if not isinstance(k, str):
                    raise PlistError(_INVALID)
        if len(stack) + 1 > max_depth:
            raise PlistError("it's nested too deeply")
        on_path.add(id(obj))
        keys = sum(len(k) + 1 for k in obj) if isinstance(obj, dict) else 0
        stack.append([obj, _children(obj), 0, 0, 1 + keys])

    push(root)
    while stack:
        frame = stack[-1]
        obj, kids, i = frame[0], frame[1], frame[2]
        if i >= len(kids):
            stack.pop()
            on_path.discard(id(obj))
            h, w = frame[3] + 1, frame[4]
            height[id(obj)] = h
            size[id(obj)] = w
            if stack:
                parent = stack[-1]
                parent[3] = max(parent[3], h)
                parent[4] += w
                if parent[4] > max_weight:
                    raise PlistError(_INVALID)
            continue
        frame[2] = i + 1
        child = kids[i]
        if _children(child) is None:
            frame[4] += _weight(child)
            if frame[4] > max_weight:
                raise PlistError(_INVALID)
            continue
        cid = id(child)
        if cid in on_path:
            raise PlistError(_INVALID)  # a binary plist that contains itself
        if cid in height:
            if len(stack) + height[cid] > max_depth:
                raise PlistError("it's nested too deeply")
            frame[3] = max(frame[3], height[cid])
            frame[4] += size[cid]
            if frame[4] > max_weight:
                raise PlistError(_INVALID)
            continue
        push(child)


def load_plist_dict(data: bytes, max_bytes: int = MAX_PLIST_BYTES, max_keys: int = 512,
                    max_depth: int = 8) -> dict:
    """Parse an untrusted plist (XML or binary) whose top level is a dictionary.

    Raises PlistError with a short user-facing reason.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise PlistError(_INVALID)
    data = bytes(data)
    if len(data) > max_bytes:
        raise PlistError(f"it's over {max_bytes // 1024} KB")
    if data.startswith(_BINARY_MAGIC):
        fmt = plistlib.FMT_BINARY
    else:
        head = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
        if not head.lstrip().startswith(_XML_STARTS):
            # Also refuses UTF-16/32 XML, which the byte checks below could not see into.
            raise PlistError(_INVALID)
        if b"<!ENTITY" in data.upper() or _DOCTYPE_SUBSET.search(data):
            raise PlistError(_INVALID)
        fmt = plistlib.FMT_XML
    try:
        value = plistlib.loads(data, fmt=fmt)
    except Exception:  # includes RecursionError, ExpatError, InvalidFileException
        raise PlistError(_INVALID) from None
    if not isinstance(value, dict):
        raise PlistError("the top level must be a dictionary")
    if len(value) > max_keys:
        raise PlistError("it has too many keys")
    _check_tree(value, max_depth, max_weight=8 * max(max_bytes, 1024))
    return value


def canonical_xml(d: dict) -> bytes:
    return plistlib.dumps(d, fmt=plistlib.FMT_XML, sort_keys=True)
