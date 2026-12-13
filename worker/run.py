"""The worker: takes queued jobs one at a time and runs cyan on them.

It has no network, a read-only root filesystem and runs as a non-root user.
Everything it writes goes into the job's own folder on the jobs volume.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Optional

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
TICK = 1.0  # how often a running job checks cancel, timeout and progress
LOG_TAIL = 20
SIGKILL = getattr(signal, "SIGKILL", 9)

# Progress: cyan's "[*] ..." lines, possibly wrapped in ANSI colour codes.
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STAGES = ("check", "unpack", "patch", "pack")


def stage_of(line: str) -> Optional[str]:
    """The stage a (colour-stripped) cyan output line belongs to, or None."""
    line = line.strip()
    if not line.startswith("[*] "):
        return None
    text = line[4:].lower()
    if text.startswith("extracting ipa"):
        return "unpack"
    if text.startswith("generating ipa with compression level"):
        return "pack"
    if text.startswith(("generated ipa", "deleting temporary")):
        return None
    return "patch"


def _mb(n: int) -> int:
    return int((n + MB // 2) // MB)


class JobError(Exception):
    pass


def build_command(job: jq.Job) -> list[str]:
    """Validate the job's inputs and build cyan's argument list (no shell)."""
    return build_command_report(job)[0]


def build_command_report(job: jq.Job) -> tuple[list[str], safety.ZipReport]:
    """build_command(), plus the .ipa's ZipReport (entries and unpacked size)."""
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
    report = safety.check_ipa(ipa, MAX_UNPACKED, MAX_ENTRIES)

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
    return cmd, report


def _timings(marks: dict, end: float) -> dict:
    """Seconds per cyan stage, from the monotonic time each stage's first line was seen."""
    seen = [s for s in STAGES[1:] if s in marks]
    out = {}
    for i, s in enumerate(seen):
        stop = marks[seen[i + 1]] if i + 1 < len(seen) else marks.get("generated", end)
        out[s] = round(max(0.0, stop - marks[s]), 1)
    return out


def run_tool(job: jq.Job, cmd: list[str], started: Optional[float] = None,
             timings: Optional[dict] = None, seen: Optional[dict] = None) -> tuple[str, list[str]]:
    """Run cyan with a time limit and a disk-use watchdog. Returns (outcome, log tail).

    While it runs, the current stage goes into status.json (RUNNING, best effort);
    seconds per stage are added to `timings` when a dict is given. `seen["injected"]`
    becomes True when any injection line appears anywhere in the output (the returned
    tail keeps only the last LOG_TAIL lines, so it cannot answer that on its own).
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": job.p("tmp"),
        "TMPDIR": job.p("tmp"),  # cyan unpacks into tempfile.TemporaryDirectory()
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",  # so stage lines arrive while cyan works, not at exit
    }
    inputs = jq.dir_size(job.p("in"))
    disk_cap = inputs + 2 * MAX_UNPACKED  # unpacked app + new .ipa
    tail: deque[str] = deque(maxlen=LOG_TAIL)
    marks: dict[str, float] = {}  # stage -> monotonic time of its first line; shared with reader()
    if started is None:
        started = time.time()

    proc = subprocess.Popen(
        cmd, cwd=job.p("tmp"), env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, text=True, errors="replace",
    )

    def reader():
        assert proc.stdout is not None
        current = 0  # index into STAGES; stages only move forward
        for line in proc.stdout:
            line = ANSI.sub("", line).rstrip()
            if not line:
                continue
            tail.append(line[:300])
            if seen is not None and _INJECTED.match(line):
                seen["injected"] = True
            stage = stage_of(line)
            if stage is None:
                if "pack" in marks and "generated" not in marks \
                        and line.strip().lower().startswith("[*] generated ipa"):
                    marks["generated"] = time.monotonic()
                continue
            idx = STAGES.index(stage)
            if idx > current and (stage != "patch" or "unpack" in marks):
                marks[stage] = time.monotonic()
                current = idx

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    deadline = time.monotonic() + TIMEOUT
    next_scan = time.monotonic()
    written = "check"
    writes = 0
    outcome = ""
    while proc.poll() is None:
        try:
            proc.wait(timeout=TICK)
        except subprocess.TimeoutExpired:
            pass
        if proc.returncode is not None:
            break
        now = time.monotonic()
        latest = max((s for s in STAGES[1:] if s in marks), key=STAGES.index, default=None)
        if latest and latest != written and writes < 4:
            written = latest
            writes += 1
            try:
                job.set_status(jq.RUNNING, started=started, stage=latest)
            except OSError:
                pass
        if job.cancel_requested():
            outcome = "cancelled"
        elif now > deadline:
            outcome = "timeout"
        elif now >= next_scan:
            used = jq.dir_size(job.path, stop_after=disk_cap)
            took = time.monotonic() - now
            # Slow scans back off, but never past 30 s, so the disk limit still holds.
            next_scan = time.monotonic() + min(30.0, max(3.0, 20 * took))
            if used > disk_cap:
                outcome = "too_big"
        if outcome:
            try:
                os.killpg(proc.pid, SIGKILL)
            except ProcessLookupError:
                pass
            break
    proc.wait()
    end = time.monotonic()
    t.join(timeout=5)
    if not t.is_alive() and proc.stdout is not None:
        proc.stdout.close()
    if not outcome:
        if proc.returncode == 0:
            outcome = "ok"
        elif proc.returncode == -SIGKILL:
            outcome = "oom"  # killed by the kernel (memory limit); we did not kill it
        else:
            outcome = "failed"
    if timings is not None:
        timings.update(_timings(dict(marks), end))
    return outcome, list(tail)


# cyan prints "[*] injected X" for every item it adds, "[*] auto-injected X" for a dependency it adds,
# and only "[?] X already existed, replacing" when the item was already in the app (a re-patch).
_INJECTED = re.compile(r"^(?:\[\*\] (?:auto-)?injected |\[\?\] .+ already existed, replacing$)")


def expects_injection(spec: dict) -> bool:
    """True when the user sent tweaks (.deb or .dylib) that must end up injected."""
    return any(isinstance(n, str) and n.lower().endswith((".deb", ".dylib"))
               for n in (spec.get("files") or []))


def injected_any(tail: list) -> bool:
    return any(isinstance(line, str) and _INJECTED.match(line) for line in tail)


def process(job: jq.Job) -> None:
    log.info("job %s: start", job.id)
    started = time.time()
    job.set_status(jq.RUNNING, started=started, stage="check")
    tail: list[str] = []
    timings: dict[str, float] = {}
    report: Optional[safety.ZipReport] = None
    in_bytes = jq.dir_size(job.p("in"))
    try:
        t0 = time.monotonic()
        try:
            cmd, report = build_command_report(job)
        finally:
            timings["check"] = round(time.monotonic() - t0, 1)
        seen: dict = {}
        outcome, tail = run_tool(job, cmd, started, timings, seen)
        # cyan carries on when a .deb can't be unpacked (e.g. tar lacking a decompressor) or holds
        # nothing injectable, and then repacks the app unchanged. Never report that as a success.
        # `seen` covers the whole output; the tail check only helps callers that replace run_tool.
        if outcome == "ok" and expects_injection(job.spec) \
                and not (seen.get("injected") or injected_any(tail)):
            outcome = "nothing_injected"
    except (safety.UnsafeInput, JobError) as e:
        outcome, tail = "rejected", [str(e)]
    except Exception as e:  # never let one job kill the worker
        log.exception("job %s: unexpected error", job.id)
        outcome, tail = "failed", [f"internal error: {type(e).__name__}"]
    finally:
        job.delete_inputs()

    sizes = {"in_mb": _mb(in_bytes)}
    if report is not None:
        sizes["unpacked_mb"] = _mb(report.unpacked)
    timings = {k: timings[k] for k in STAGES if k in timings}
    out = job.p("out", "patched.ipa")
    if outcome == "ok" and os.path.isfile(out):
        size = os.path.getsize(out)
        sizes["out_mb"] = _mb(size)
        job.set_status(jq.DONE, result="out/patched.ipa", size=size, log=tail,
                       started=started, finished=time.time(), reason="ok",
                       timings=timings, **sizes)
    elif outcome == "cancelled":
        job.set_status(jq.CANCELLED, started=started, finished=time.time(), reason="cancelled",
                       timings=timings, **sizes)
    else:
        messages = {
            "timeout": f"stopped: took longer than {TIMEOUT // 60} minutes",
            "too_big": "stopped: the job used more disk than allowed",
            "oom": "stopped: ran out of memory (2 GB limit)",
            "rejected": "rejected before patching",
            "nothing_injected": "no tweak was injected",
            "failed": "the patching tool failed",
            "ok": "the patching tool did not produce an .ipa",
        }
        reason = outcome if outcome in ("timeout", "too_big", "rejected", "oom", "nothing_injected") else "failed"
        if reason == "failed" and any("is encrypted" in line for line in tail):
            reason = "encrypted"
        try:
            os.remove(out)
        except FileNotFoundError:
            pass
        job.set_status(jq.FAILED, error=messages.get(outcome, outcome), log=tail,
                       started=started, finished=time.time(), reason=reason,
                       timings=timings, **sizes)
        if outcome == "ok":
            outcome = "failed"  # no .ipa: log it as the failure it is
    log.info("%s", _summary(job.id, outcome, sizes, timings, time.time() - started))


def _summary(job_id: str, outcome: str, sizes: dict, timings: dict, total: float) -> str:
    """One log line per job: the random job id, sizes and seconds only (no names, no user ids)."""
    def num(v, f):
        return "-" if v is None else f % v
    parts = [f"job {job_id}: {outcome}"]
    parts += [f"{k}={num(sizes.get(k), '%d')}" for k in ("in_mb", "unpacked_mb", "out_mb")]
    parts += [f"{k}={num(timings.get(k), '%.1f')}" for k in STAGES]
    parts.append(f"total={total:.1f}")
    return " ".join(parts)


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
