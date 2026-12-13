"""The worker: takes queued jobs one at a time and runs cyan on them.

It has no network, a read-only root filesystem and runs as a non-root user.
Everything it writes goes into the job's own folder on the jobs volume.
"""

from __future__ import annotations

import logging
import os
import plistlib
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from collections import deque
from typing import Optional

from common import jobqueue as jq
from common import options as opt
from common import plistcheck
from worker import preflight, safety, thumb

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
PROGRESS_EVERY = 3.0  # at most one progress-only status write per this many seconds
SCAN_EVERY = 3.0  # during unpack/pack, scan the job folder at least this often when scans are fast
FAST_SCAN = 0.15  # a scan faster than this (seconds) counts as fast
ITEM_MAX = 60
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


# Lines that name one injected item (a .deb may expand to several, so there is no total).
INJECTED = ("[*] injected ", "[*] auto-injected ")
_DROP_CATEGORIES = ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")  # control, format (bidi), unassigned


def clean_item(text: str) -> str:
    """A display-safe base name: no path, no control or bidi characters, at most ITEM_MAX chars.

    The text comes from cyan's output about user files, so it is untrusted; the UI escapes it again.
    """
    text = ANSI.sub("", text)
    text = "".join(" " if c.isspace() else c for c in text
                   if c.isspace() or unicodedata.category(c) not in _DROP_CATEGORIES)
    text = text.strip().strip("\"'").strip()
    text = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
    text = " ".join(text.split())
    return text[:ITEM_MAX]


def injected_item(line: str) -> Optional[str]:
    """For an "[*] injected X" / "[*] auto-injected X" line, the cleaned X ("" if nothing is left);
    None for any other line."""
    line = ANSI.sub("", line).strip()
    low = line.lower()
    for prefix in INJECTED:
        if low.startswith(prefix):
            return clean_item(line[len(prefix):])
    return None


def pct(part: int, total: int) -> int:
    """part / total as a whole percentage, 0..99 (100 is only shown once a stage has passed)."""
    total = max(1, int(total))
    return max(0, min(99, int(max(0, int(part)) * 100 // total)))


def pack_estimate(options, unpacked: int, ipa_bytes: int) -> int:
    """Expected size of the new .ipa: the unpacked size when stored (compression 0), else the
    input .ipa's size; 0 when that is unknown (pct() still divides by at least 1 byte)."""
    c = (options or {}).get("compress", opt.COMPRESS_DEFAULT) if isinstance(options, dict) else None
    stored = isinstance(c, int) and not isinstance(c, bool) and c == 0
    return max(0, int(unpacked if stored else ipa_bytes))


def scan_sizes(path: str, stop_after: Optional[int] = None) -> tuple[int, dict]:
    """One walk: total size of regular files under path (no symlinks) and per top-level folder.

    Like jq.dir_size, it stops early once the total passes stop_after.
    """
    total = 0
    per: dict[str, int] = {}
    stack: list[tuple[str, Optional[str]]] = [(path, None)]
    while stack:
        cur, top = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append((e.path, top if top is not None else e.name))
                        elif e.is_file(follow_symlinks=False):
                            size = e.stat(follow_symlinks=False).st_size
                            total += size
                            if top is not None:
                                per[top] = per.get(top, 0) + size
                    except OSError:
                        continue
                    if stop_after is not None and total > stop_after:
                        return total, per
        except OSError:
            continue
    return total, per


class StatusReporter:
    """Writes the RUNNING status: on every stage change (at most 4 times), and when only the
    progress changed, at most once every PROGRESS_EVERY seconds. Best effort: OSError is ignored."""

    def __init__(self, job: jq.Job, started: float, clock=time.monotonic):
        self.job = job
        self.started = started
        self.clock = clock
        self.stage = "check"
        self.progress: dict = {}
        self.stage_writes = 0
        self.last = None  # clock() of the last write

    def update(self, stage: Optional[str], progress: Optional[dict]) -> bool:
        progress = dict(progress or {})
        now = self.clock()
        if stage and stage != self.stage:
            if self.stage_writes >= 4:
                return False
            self.stage_writes += 1
            self.stage = stage
        elif not stage or progress == self.progress or (
                self.last is not None and now - self.last < PROGRESS_EVERY):
            return False
        self.progress = progress
        self.last = now
        extra = {"progress": progress} if progress else {}
        try:
            self.job.set_status(jq.RUNNING, started=self.started, stage=self.stage, **extra)
        except OSError:
            pass
        return True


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
    game = opt.plist_keys(spec.get("options") or {})
    for key, fixed, flag in (("plist", "merge.plist", "-l"),
                             ("entitlements", "app.entitlements", "-x")):
        name = spec.get(key)
        if not name:
            if flag == "-l" and game:
                cmd += [flag, game_plist(job, game, None)]
            continue
        if name != fixed:
            raise JobError("bad input file name")
        path = in_file(name)
        safety.check_plist(path)
        if flag == "-l" and game:
            path = game_plist(job, game, path)
        cmd += [flag, path]
    cmd += opt.option_args(spec.get("options") or {})
    return cmd, report


GAME_PLIST = "game-merge.plist"


def game_plist(job: jq.Job, game: dict, user_plist: Optional[str]) -> str:
    """Write the game settings, merged with the user's (already checked) merge.plist, to the job's
    tmp folder and return its path: cyan takes one -l, and the user's own keys win.

    Both inputs are already safe (the user's file passed check_plist, the game keys are fixed
    bools), so the merged file is not checked again: the extra keys must not push a merge.plist
    that passed on its own over a limit. It is written as a binary plist, which keeps every type
    the user's file can hold (UIDs too) and stays about as small as the user's own file.
    """
    merged = dict(game)
    if user_plist:
        with open(user_plist, "rb") as f:
            data = f.read(plistcheck.MAX_PLIST_BYTES + 1)
        try:
            merged.update(plistcheck.load_plist_dict(data))
        except plistcheck.PlistError as e:
            raise safety.UnsafeInput(f"{os.path.basename(user_plist)}: {e}")
    os.makedirs(job.p("tmp"), mode=0o700, exist_ok=True)
    path = job.p("tmp", GAME_PLIST)
    try:
        data = plistlib.dumps(merged, fmt=plistlib.FMT_BINARY, sort_keys=True)
    except (TypeError, ValueError, OverflowError):
        raise safety.UnsafeInput("merge.plist: it isn't a valid plist") from None
    with open(path, "wb") as f:
        f.write(data)
    return path


def _timings(marks: dict, end: float) -> dict:
    """Seconds per cyan stage, from the monotonic time each stage's first line was seen."""
    seen = [s for s in STAGES[1:] if s in marks]
    out = {}
    for i, s in enumerate(seen):
        stop = marks[seen[i + 1]] if i + 1 < len(seen) else marks.get("generated", end)
        out[s] = round(max(0.0, stop - marks[s]), 1)
    return out


def run_tool(job: jq.Job, cmd: list[str], started: Optional[float] = None,
             timings: Optional[dict] = None, seen: Optional[dict] = None,
             report: Optional[safety.ZipReport] = None) -> tuple[str, list[str]]:
    """Run cyan with a time limit and a disk-use watchdog. Returns (outcome, log tail).

    While it runs, the current stage and its progress go into status.json (RUNNING, best
    effort); seconds per stage are added to `timings` when a dict is given. Unpack and pack
    percentages need `report` (the .ipa's unpacked size); without it only the stage is shown.
    `seen["injected"]` becomes True when any injection line appears anywhere in the output
    (the returned tail keeps only the last LOG_TAIL lines, so it cannot answer that on its own),
    and `seen["replaced"]` lists the cleaned names cyan said it replaced ("[?] X already existed,
    replacing"), at most preflight.MAX_WARNINGS.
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
    injected = [(0, "")]  # [(count, latest item)], replaced whole by reader(), read by the loop
    if started is None:
        started = time.time()
    unpacked = report.unpacked if report is not None else 0
    try:
        ipa_bytes = os.path.getsize(job.p("in", str(job.spec.get("ipa") or "")))
    except OSError:
        ipa_bytes = 0
    pack_total = pack_estimate(job.spec.get("options"), unpacked, ipa_bytes)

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
            item = injected_item(line)
            if item is not None:
                injected[0] = (injected[0][0] + 1, item or injected[0][1])
            if seen is not None and _INJECTED.match(line):
                seen["injected"] = True
                dup = preflight.dup_item(line)
                if dup:
                    replaced = seen.setdefault("replaced", [])
                    if dup not in replaced and len(replaced) < preflight.MAX_WARNINGS:
                        replaced.append(dup)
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
    took = 0.0
    sizes: dict[str, int] = {}  # top-level folder -> bytes, from the last scan
    status = StatusReporter(job, started)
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
        measured = latest in ("unpack", "pack") and took < FAST_SCAN
        if measured and latest != status.stage:
            next_scan = now  # a new measured stage: measure it right away
        if job.cancel_requested():
            outcome = "cancelled"
        elif now > deadline:
            outcome = "timeout"
        elif now >= next_scan:
            used, sizes = scan_sizes(job.path, stop_after=disk_cap)
            took = time.monotonic() - now
            # Slow scans back off, but never past 30 s, so the disk limit still holds.
            every = min(30.0, max(3.0, 20 * took))
            if latest in ("unpack", "pack") and took < FAST_SCAN:
                every = min(every, SCAN_EVERY)  # so the percentage moves
            next_scan = time.monotonic() + every
            if used > disk_cap:
                outcome = "too_big"
        if outcome:
            try:
                os.killpg(proc.pid, SIGKILL)
            except ProcessLookupError:
                pass
            break
        progress: dict = {}
        if latest == "unpack" and unpacked > 0:
            progress = {"pct": pct(sizes.get("tmp", 0), unpacked)}
        elif latest == "pack" and pack_total > 0:
            progress = {"pct": pct(sizes.get("out", 0), pack_total)}
        elif latest == "patch":
            done, item = injected[0]
            if done > 0:
                progress = {"done": done, "item": item} if item else {"done": done}
        status.update(latest, progress)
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
    seen: dict = {}
    try:
        t0 = time.monotonic()
        try:
            cmd, report = build_command_report(job)
        finally:
            timings["check"] = round(time.monotonic() - t0, 1)
        outcome, tail = run_tool(job, cmd, started, timings, seen, report=report)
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
    warnings: Optional[list] = None
    if outcome == "ok" and os.path.isfile(out):
        size = os.path.getsize(out)
        sizes["out_mb"] = _mb(size)
        add_thumbnail(job, out)
        replaced = list(seen.get("replaced") or []) or preflight.dup_items(tail)
        warnings = check_output(job, out, replaced)
        job.set_status(jq.DONE, result="out/patched.ipa", size=size, log=tail,
                       started=started, finished=time.time(), reason="ok",
                       timings=timings, warnings=warnings, **sizes)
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
    log.info("%s", _summary(job.id, outcome, sizes, timings, time.time() - started, warnings))


CHECK_LIMIT = preflight.TIME_LIMIT


def check_output(job: jq.Job, ipa: str, replaced: list) -> list:
    """The pre-flight warnings for the patched .ipa (worker/preflight.py), before DONE is written.
    Best effort, time-boxed: it never fails the job. Logs counts only, never names."""
    thin = bool((job.spec.get("options") or {}).get("thin")) if isinstance(job.spec, dict) else False
    try:
        warnings, complete = preflight.scan(ipa, thin, replaced, CHECK_LIMIT)
    except Exception as e:  # noqa: BLE001 - scan does not raise; belt and braces
        log.info("job %s: checks skipped (%s)", job.id, type(e).__name__)
        return []
    if not complete:
        log.info("job %s: checks incomplete", job.id)
    return warnings


THUMB = "thumb.jpg"
THUMB_LIMIT = thumb.TIME_LIMIT


def add_thumbnail(job: jq.Job, ipa: str) -> bool:
    """out/thumb.jpg from the patched .ipa's icon, before DONE is written (the bot sends it with
    the file when it exists). Best effort, time-boxed: it never fails the job."""
    try:
        made, why = thumb.make_thumb(ipa, job.p("out", THUMB), bool(job.spec.get("icon")),
                                     THUMB_LIMIT)
    except Exception as e:  # noqa: BLE001 - make_thumb does not raise; belt and braces
        made, why = False, type(e).__name__
    if not made:
        log.info("job %s: no thumbnail (%s)", job.id, why)
    return made


def _summary(job_id: str, outcome: str, sizes: dict, timings: dict, total: float,
             warnings: Optional[list] = None) -> str:
    """One log line per job: the random job id, sizes, seconds and the warning count only (no
    names, no user ids). warnings=N appears on a DONE job only."""
    def num(v, f):
        return "-" if v is None else f % v
    parts = [f"job {job_id}: {outcome}"]
    parts += [f"{k}={num(sizes.get(k), '%d')}" for k in ("in_mb", "unpacked_mb", "out_mb")]
    parts += [f"{k}={num(timings.get(k), '%.1f')}" for k in STAGES]
    parts.append(f"total={total:.1f}")
    if warnings is not None:
        parts.append(f"warnings={len(warnings)}")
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
