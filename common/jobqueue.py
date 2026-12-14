"""A tiny file-based job queue shared by the bot and the worker.

Each job is a folder under JOBS_DIR:

    <job_id>/
        job.json      what to do (written by the bot, read by the worker)
        status.json   where it is (written atomically by whoever owns the current state)
        cancel        present if the user asked to cancel
        in/           inputs (deleted by the worker when it finishes)
        out/          result (patched.ipa)
        tmp/          scratch space for the patching tool

States: staging -> queued -> running -> done | failed | cancelled
The bot owns staging/queued/cancel; the worker owns running/done/failed.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from typing import Optional

STAGING = "staging"
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
ACTIVE_STATES = (QUEUED, RUNNING)

_JOB_ID_RE = re.compile(r"^[0-9]{10}-[0-9a-f]{12}$")


def new_job_id() -> str:
    return f"{int(time.time()):010d}-{secrets.token_hex(6)}"


def is_job_id(name: str) -> bool:
    return bool(_JOB_ID_RE.match(name))


def _write_json_atomic(path: str, data: dict) -> None:
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


@dataclass
class Job:
    root: str
    id: str
    spec: dict = field(default_factory=dict)
    status: dict = field(default_factory=dict)

    @property
    def path(self) -> str:
        return os.path.join(self.root, self.id)

    def p(self, *parts: str) -> str:
        return os.path.join(self.path, *parts)

    @property
    def state(self) -> str:
        return self.status.get("state", "")

    @property
    def created(self) -> float:
        return float(self.spec.get("created", 0))

    def save_spec(self) -> None:
        _write_json_atomic(self.p("job.json"), self.spec)

    def set_status(self, state: str, **extra) -> None:
        self.status = {"state": state, "updated": time.time(), **extra}
        _write_json_atomic(self.p("status.json"), self.status)

    def reload(self) -> "Job":
        self.spec = _read_json(self.p("job.json")) or {}
        self.status = _read_json(self.p("status.json")) or {}
        return self

    def cancel_requested(self) -> bool:
        return os.path.exists(self.p("cancel"))

    def request_cancel(self) -> None:
        with open(self.p("cancel"), "w"):
            pass

    def delete(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)

    def delete_inputs(self) -> None:
        shutil.rmtree(self.p("in"), ignore_errors=True)
        shutil.rmtree(self.p("tmp"), ignore_errors=True)


def create(root: str, user_id: int, chat_id: int) -> Job:
    job = Job(root=root, id=new_job_id())
    os.makedirs(job.path, mode=0o700)
    for sub in ("in", "out", "tmp"):
        os.makedirs(job.p(sub), mode=0o700)
    job.spec = {
        "id": job.id,
        "user_id": user_id,
        "chat_id": chat_id,
        "created": time.time(),
        "ipa": None,         # file name inside in/
        "ipa_name": None,    # original file name, for the reply
        "files": [],         # file names inside in/ to inject (-f)
        "cyan": [],          # .cyan file names inside in/ (-z)
        "icon": None,        # file name inside in/ (-k)
        "options": {},
    }
    job.save_spec()
    job.set_status(STAGING)
    return job


def load(root: str, job_id: str) -> Optional[Job]:
    if not is_job_id(job_id) or not os.path.isdir(os.path.join(root, job_id)):
        return None
    job = Job(root=root, id=job_id).reload()
    return job if job.spec else None


def all_jobs(root: str) -> list[Job]:
    jobs = []
    try:
        names = os.listdir(root)
    except OSError:
        return []
    for name in names:
        job = load(root, name)
        if job is not None:
            jobs.append(job)
    jobs.sort(key=lambda j: j.created)
    return jobs


def active_jobs(root: str) -> list[Job]:
    return [j for j in all_jobs(root) if j.state in ACTIVE_STATES]


def priority(job: Job) -> int:
    """spec["priority"]: 0 runs first (staff jobs), 1 everything else. Anything but int 0 is 1."""
    p = job.spec.get("priority", 1)
    return 0 if type(p) is int and p == 0 else 1


def _queue_order(jobs: list[Job]) -> list[Job]:
    """Queued jobs in run order: by (priority, creation order). Python's sort is stable, so
    jobs with the same priority keep all_jobs' creation order."""
    return sorted((j for j in jobs if j.state == QUEUED), key=priority)


def next_queued(root: str) -> Optional[Job]:
    for job in _queue_order(all_jobs(root)):
        if not job.cancel_requested():
            return job
    return None


def queue_position(root: str, job_id: str) -> int:
    """1-based position among queued jobs (in run order); 0 if not queued."""
    queued = [j.id for j in _queue_order(all_jobs(root))]
    return queued.index(job_id) + 1 if job_id in queued else 0


def dir_size(path: str, stop_after: Optional[int] = None) -> int:
    """Total size of regular files under path, without following symlinks."""
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    if stop_after is not None and total > stop_after:
                        return total
        except OSError:
            continue
    return total
