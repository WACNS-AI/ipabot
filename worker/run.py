"""The worker: takes queued jobs one at a time and runs cyan on them.

It has no network, a read-only root filesystem and runs as a non-root user.
Everything it writes goes into the job's own folder on the jobs volume.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque

from common import jobqueue as jq
from common import options as opt
from worker import safety

log = logging.getLogger("worker")

MB = 1024 * 1024


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


JOBS_DIR = os.environ.get("JOBS_DIR", "/jobs")
CYAN = os.environ.get("CYAN_BIN", "cyan")
TIMEOUT = env_int("JOB_TIMEOUT_SEC", 600)
MAX_UNPACKED = env_int("MAX_UNPACKED_MB", 4096) * MB
MAX_ENTRIES = env_int("MAX_ZIP_ENTRIES", 200_000)
POLL = 2.0
LOG_TAIL = 20


class JobError(Exception):
    pass


def build_command(job: jq.Job) -> list[str]:
    """Validate the job's inputs and build cyan's argument list (no shell)."""
    spec = job.spec
    inp = job.p("in")

    def in_file(name) -> str:
        if not isinstance(name, str) or "/" in name or "\\" in name or name.startswith("."):
            raise JobError("bad input file name")
        path = os.path.join(inp, name)
        if not os.path.isfile(path) or os.path.islink(path):
            raise JobError(f"missing input: {name}")
        return path

    ipa = in_file(spec.get("ipa"))
    safety.check_ipa(ipa, MAX_UNPACKED, MAX_ENTRIES)

    inject: list[str] = []
    for i, name in enumerate(spec.get("files") or []):
        path = in_file(name)
        low = name.lower()
        if low.endswith(".deb"):
            safety.check_deb(path)
            inject.append(path)
        elif low.endswith(".dylib"):
            safety.check_macho(path)
            inject.append(path)
        elif low.endswith(".zip"):
            inject += safety.extract_bundle_zip(
                path, os.path.join(inp, f"bundle-{i}"), MAX_UNPACKED, MAX_ENTRIES)
        else:
            raise JobError(f"unsupported file type: {name}")

    cyans = []
    for name in spec.get("cyan") or []:
        path = in_file(name)
        safety.check_cyan_file(path, MAX_UNPACKED, MAX_ENTRIES)
        cyans.append(path)

    cmd = [CYAN, "-i", ipa, "-o", job.p("out", "patched.ipa"), "--overwrite"]
    if inject:
        cmd += ["-f", *inject]
    if cyans:
        cmd += ["-z", *cyans]
    if spec.get("icon"):
        cmd += ["-k", in_file(spec["icon"])]
    for key, fixed, flag in (("plist", "merge.plist", "-l"),
                             ("entitlements", "app.entitlements", "-x")):
        name = spec.get(key)
        if not name:
            continue
        if name != fixed:
            raise JobError("bad input file name")
        path = in_file(name)
        safety.check_plist(path)
        cmd += [flag, path]
    cmd += opt.option_args(spec.get("options") or {})
    return cmd


def run_tool(job: jq.Job, cmd: list[str]) -> tuple[str, list[str]]:
    """Run cyan with a time limit and a disk-use watchdog. Returns (outcome, log tail)."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": job.p("tmp"),
        "TMPDIR": job.p("tmp"),  # cyan unpacks into tempfile.TemporaryDirectory()
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    inputs = jq.dir_size(job.p("in"))
    disk_cap = inputs + 2 * MAX_UNPACKED  # unpacked app + new .ipa
    tail: deque[str] = deque(maxlen=LOG_TAIL)

    proc = subprocess.Popen(
        cmd, cwd=job.p("tmp"), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, text=True, errors="replace",
    )

    def reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                tail.append(line[:300])

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    deadline = time.monotonic() + TIMEOUT
    outcome = ""
    while proc.poll() is None:
        time.sleep(1.0)
        if job.cancel_requested():
            outcome = "cancelled"
        elif time.monotonic() > deadline:
            outcome = "timeout"
        elif jq.dir_size(job.path, stop_after=disk_cap) > disk_cap:
            outcome = "too_big"
        if outcome:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
    proc.wait()
    t.join(timeout=5)
    if not outcome:
        outcome = "ok" if proc.returncode == 0 else "failed"
    return outcome, list(tail)


def process(job: jq.Job) -> None:
    log.info("job %s: start", job.id)
    started = time.time()
    job.set_status(jq.RUNNING, started=started)
    tail: list[str] = []
    try:
        cmd = build_command(job)
        outcome, tail = run_tool(job, cmd)
    except (safety.UnsafeInput, JobError) as e:
        outcome, tail = "rejected", [str(e)]
    except Exception as e:  # never let one job kill the worker
        log.exception("job %s: unexpected error", job.id)
        outcome, tail = "failed", [f"internal error: {type(e).__name__}"]
    finally:
        job.delete_inputs()

    out = job.p("out", "patched.ipa")
    if outcome == "ok" and os.path.isfile(out):
        job.set_status(jq.DONE, result="out/patched.ipa", size=os.path.getsize(out), log=tail,
                       started=started, finished=time.time(), reason="ok")
    elif outcome == "cancelled":
        job.set_status(jq.CANCELLED, started=started, finished=time.time(), reason="cancelled")
    else:
        messages = {
            "timeout": f"stopped: took longer than {TIMEOUT // 60} minutes",
            "too_big": "stopped: the job used more disk than allowed",
            "rejected": "rejected before patching",
            "failed": "the patching tool failed",
            "ok": "the patching tool did not produce an .ipa",
        }
        reason = outcome if outcome in ("timeout", "too_big", "rejected") else "failed"
        if reason == "failed" and any("is encrypted" in line for line in tail):
            reason = "encrypted"
        try:
            os.remove(out)
        except FileNotFoundError:
            pass
        job.set_status(jq.FAILED, error=messages.get(outcome, outcome), log=tail,
                       started=started, finished=time.time(), reason=reason)
    log.info("job %s: %s", job.id, outcome)


def recover() -> None:
    """A job left 'running' by a crashed worker is marked failed."""
    for job in jq.all_jobs(JOBS_DIR):
        if job.state == jq.RUNNING:
            job.delete_inputs()
            started = job.status.get("started")
            if not isinstance(started, (int, float)) or isinstance(started, bool):
                started = time.time()
            job.set_status(jq.FAILED, error="the worker restarted during this job", log=[],
                           started=float(started), finished=time.time(), reason="restarted")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    recover()
    log.info("worker ready (timeout %ss, max unpacked %s MB)", TIMEOUT, MAX_UNPACKED // MB)
    while not stop.is_set():
        job = jq.next_queued(JOBS_DIR)
        if job is None:
            stop.wait(POLL)
            continue
        try:
            process(job)
        except OSError:
            # The job folder vanished (cancelled and removed by the bot) mid-run.
            log.warning("job %s: folder disappeared", job.id)


if __name__ == "__main__":
    main()
