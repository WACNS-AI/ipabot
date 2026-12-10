"""Disk clean-up: old job folders and the local Bot API server's file cache."""

from __future__ import annotations

import logging
import os
import shutil
import time

from common import jobqueue as jq

log = logging.getLogger("janitor")

# Folders the local Bot API server keeps downloaded and uploaded files in, under
# <work dir>/<bot token>/. Its own database files (*.binlog) sit next to them and
# are never touched.
MEDIA_DIRS = {
    "documents", "photos", "videos", "animations", "voice", "video_notes", "music",
    "audio", "stickers", "thumbnails", "profile_photos", "temp", "files",
}


def sweep_jobs(jobs_dir: str, ttl: int, timeout: int, now: float | None = None) -> int:
    """Delete job folders older than ttl, except a job the worker is still allowed to run."""
    now = time.time() if now is None else now
    removed = 0
    for job in jq.all_jobs(jobs_dir):
        age = now - job.created
        if job.state == jq.RUNNING:
            started = float(job.status.get("started", job.created))
            if now - started < timeout + 300:
                continue
        elif job.state == jq.QUEUED and age < ttl + timeout:
            continue
        elif age < ttl:
            continue
        job.delete()
        removed += 1
    # Anything in the jobs folder that is not a job (half-written, stray) and is old.
    try:
        for name in os.listdir(jobs_dir):
            path = os.path.join(jobs_dir, name)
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
