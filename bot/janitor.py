"""Disk clean-up: old job folders, Patch again recipes and the local Bot API server's file cache.

The tweak library (<jobs>/.library) and the presets (<jobs>/.presets) are never swept: they hold
what each user chose to keep.
"""

from __future__ import annotations

import logging
import os
import shutil
import time

from common import jobqueue as jq

log = logging.getLogger("janitor")

# <jobs>/.recipes/<uid>.json: one Patch again recipe per user. sweep_jobs never touches the folder;
# sweep_recipes deletes recipes (and half-written temp files) older than RECIPE_TTL.
RECIPES = ".recipes"
RECIPE_TTL = 7 * 86400
# <jobs>/.library/<uid>.json: each user's saved tweaks (Telegram file ids). Kept until the user
# removes an item; sweep_jobs never touches the folder.
LIBRARY = ".library"
# <jobs>/.presets/<uid>.json: each user's saved option presets (no file ids). Kept until the user
# deletes a preset; sweep_jobs never touches the folder.
PRESETS = ".presets"

# Folders the local Bot API server keeps downloaded and uploaded files in, under
# <work dir>/<bot token>/. Its own database files (*.binlog) sit next to them and
# are never touched.
MEDIA_DIRS = {
    "documents", "photos", "videos", "animations", "voice", "video_notes", "music",
    "audio", "stickers", "thumbnails", "profile_photos", "temp", "files",
}


def sweep_jobs(jobs_dir: str, ttl: int, timeout: int, now: float | None = None,
               keep: frozenset = frozenset()) -> int:
    """Delete job folders older than ttl, except a job the worker is still allowed to run.

    keep: ids the bot is still delivering (its tracked jobs); never deleted here.
    A finished job's age counts from when it finished, not from when it was created, so a
    long job that ends just now is not deleted before the bot can send the result.
    """
    now = time.time() if now is None else now
    removed = 0
    for job in jq.all_jobs(jobs_dir):
        if job.id in keep:
            continue
        age = now - job.created
        if job.state == jq.RUNNING:
            started = float(job.status.get("started", job.created))
            if now - started < timeout + 300:
                continue
        elif job.state == jq.QUEUED and age < ttl + timeout:
            continue
        elif job.state in (jq.DONE, jq.FAILED, jq.CANCELLED):
            try:
                ended = float(job.status.get("finished") or job.status.get("updated") or job.created)
            except (TypeError, ValueError):
                ended = job.created
            if now - ended < ttl:
                continue
        elif age < ttl:
            continue
        job.delete()
        removed += 1
    # Anything in the jobs folder that is not a job (half-written, stray) and is old.
    try:
        for name in os.listdir(jobs_dir):
            path = os.path.join(jobs_dir, name)
            if name == RECIPES:
                continue  # swept by sweep_recipes, on its own (longer) clock
            if name in (LIBRARY, PRESETS):
                continue  # the users' saved tweaks and presets: never swept
            if jq.is_job_id(name) and os.path.isfile(os.path.join(path, "job.json")):
                continue
            try:
                if now - os.lstat(path).st_mtime > ttl:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.remove(path)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def sweep_recipes(jobs_dir: str, ttl: int = RECIPE_TTL, now: float | None = None) -> int:
    """Delete Patch again recipes (and stray temp files) in <jobs>/.recipes older than ttl."""
    now = time.time() if now is None else now
    root = os.path.join(jobs_dir, RECIPES)
    removed = 0
    if os.path.islink(root) or not os.path.isdir(root):
        return 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(root, name)
        try:
            st = os.lstat(path)
            if now - st.st_mtime <= ttl:
                continue
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed


def sweep_bot_api_cache(bot_api_dir: str, ttl: int, now: float | None = None) -> int:
    now = time.time() if now is None else now
    removed = 0
    try:
        bots = [e for e in os.scandir(bot_api_dir) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0
    for bot_dir in bots:
        for media in MEDIA_DIRS:
            root = os.path.join(bot_dir.path, media)
            if not os.path.isdir(root) or os.path.islink(root):
                continue
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    p = os.path.join(dirpath, f)
                    try:
                        st = os.lstat(p)
                        if now - st.st_mtime > ttl:
                            os.remove(p)
                            removed += 1
                    except OSError:
                        pass
    return removed


def free_bytes(path: str) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0
