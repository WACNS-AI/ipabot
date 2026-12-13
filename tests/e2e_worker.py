"""End-to-end test of the worker image: runs real jobs through worker.run.process()
with the real cyan, LIEF, lipo and ldid, inside the locked-down container.

Run it in CI on an arm64 runner (see .github/workflows/worker-e2e.yml):

    docker run --rm --network none --read-only --user 101:101 --tmpfs /tmp \
      -v "$WORK":/t -v "$PWD/tests":/tests:ro ipabot-worker:e2e python /tests/e2e_worker.py /t

It builds a tiny test app from Mach-O binaries that ship with cyan (no download).
"""

from __future__ import annotations

import glob
import io
import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
import zipfile

ROOT = sys.argv[1] if len(sys.argv) > 1 else "/t"
JOBS = os.path.join(ROOT, "jobs")
os.environ["JOBS_DIR"] = JOBS
os.environ.setdefault("JOB_TIMEOUT_SEC", "300")

from common import jobqueue as jq  # noqa: E402
from worker import preflight, run  # noqa: E402

EXTRAS = "/opt/cyan/cyan/extras"
TOOLS = "/opt/cyan/cyan/tools/Linux/aarch64"
MAIN_BIN = f"{EXTRAS}/Cephei.framework/Cephei"
DYLIB = f"{EXTRAS}/CepheiPrefs.framework/CepheiPrefs"

failures = 0


def check(cond: bool, what: str) -> None:
    global failures
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures += 1


def make_ipa(path: str, extra_info: dict | None = None, files: dict | None = None) -> None:
    info = {"CFBundleExecutable": "Test", "CFBundleIdentifier": "com.example.test", "CFBundleName": "Test",
            "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1", "MinimumOSVersion": "14.0",
            "CFBundlePackageType": "APPL", **(extra_info or {})}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Payload/Test.app/Info.plist", plistlib.dumps(info))
        z.write(MAIN_BIN, "Payload/Test.app/Test")
        for name, data in (files or {}).items():
            z.writestr(name, data)
        # A watch app, so "remove watch app" has something to remove.
        z.writestr("Payload/Test.app/Watch/W.app/Info.plist", plistlib.dumps({"CFBundleExecutable": "W"}))


def make_deb(path: str, comp: str = "gz", dylib_name: str = "DebTweak.dylib") -> None:
    """A minimal rootless-style .deb holding one tweak dylib; data.tar compressed as `comp`
    (gz, xz, bz2, lzma or zst). dylib_name=None makes a .deb with nothing injectable."""
    work = path + ".d"
    os.makedirs(work, exist_ok=True)

    def tgz(name: str, members: dict[str, bytes]) -> str:
        out = os.path.join(work, name)
        with tarfile.open(out, "w:gz") as t:
            for arc, data in members.items():
                ti = tarfile.TarInfo(arc)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
        return out

    with open(os.path.join(work, "debian-binary"), "w") as f:
        f.write("2.0\n")
    ctrl = tgz("control.tar.gz", {"./control": b"Package: com.example.tweak\nVersion: 1.0\nArchitecture: iphoneos-arm64\n"})
    with open(DYLIB, "rb") as f:
        dylib = f.read()
    members = ({f"./var/jb/Library/MobileSubstrate/DynamicLibraries/{dylib_name}": dylib} if dylib_name
               else {"./var/jb/usr/share/doc/readme.txt": b"nothing to inject"})
    raw_tar = io.BytesIO()
    with tarfile.open(fileobj=raw_tar, mode="w") as t:
        for arc, blob in members.items():
            ti = tarfile.TarInfo(arc)
            ti.size = len(blob)
            t.addfile(ti, io.BytesIO(blob))
    raw = raw_tar.getvalue()
    data = os.path.join(work, f"data.tar.{comp}")
    if comp == "gz":
        import gzip
        blob = gzip.compress(raw)
    elif comp == "xz":
        import lzma
        blob = lzma.compress(raw, format=lzma.FORMAT_XZ)
    elif comp == "lzma":
        import lzma
        blob = lzma.compress(raw, format=lzma.FORMAT_ALONE)
    elif comp == "bz2":
        import bz2
        blob = bz2.compress(raw)
    elif comp == "zst":
        blob = subprocess.run(["zstd", "-q", "-c"], input=raw, capture_output=True, check=True).stdout
    else:
        raise ValueError(comp)
    with open(data, "wb") as f:
        f.write(blob)
    subprocess.run(["ar", "rc", path, os.path.join(work, "debian-binary"), ctrl, data], check=True)
    shutil.rmtree(work)


def new_job(extra_info: dict | None = None, files: dict | None = None, **spec) -> jq.Job:
    job = jq.create(JOBS, 1, 1)
    make_ipa(job.p("in", "app.ipa"), extra_info, files)
    job.spec.update(ipa="app.ipa", ipa_name="Test.ipa", **spec)
    job.save_spec()
    job.set_status(jq.QUEUED)
    return job


def show_timings(case: str, job: jq.Job) -> None:
    """Print seconds per stage and sizes (no names), so the CI log carries arm64 numbers."""
    t = job.status.get("timings") or {}
    parts = [f"{k}={t[k]:.1f}" for k in run.STAGES if isinstance(t.get(k), (int, float))]
    sizes = [f"{k}={job.status[k]}" for k in ("in_mb", "unpacked_mb", "out_mb") if k in job.status]
    total = job.status.get("finished", 0) - job.status.get("started", 0)
    print(f"   TIMINGS {case}: {' '.join(parts + sizes)} total={total:.1f}", flush=True)


def result(job: jq.Job, case: str):
    job.reload()
    out = job.p("out", "patched.ipa")
    print(f"   state={job.state} error={job.status.get('error')}", flush=True)
    log = job.status.get("log") or []
    for line in log:
        print("   |", line, flush=True)
    show_timings(case, job)
    check(not any("\x1b" in line or "[96m" in line for line in log), f"{case}: no colour codes in the log")
    if job.state == jq.DONE:
        t = job.status.get("timings") or {}
        check(all(isinstance(t.get(k), (int, float)) and t[k] >= 0 for k in ("unpack", "pack")),
              f"{case}: timings has unpack and pack")
        check(type(job.status.get("unpacked_mb")) is int, f"{case}: unpacked_mb is an integer")
        check("stage" not in job.status and "progress" not in job.status,
              f"{case}: no stage or progress left in the final status")
        warnings = job.status.get("warnings")
        check(isinstance(warnings, list) and len(warnings) <= preflight.MAX_WARNINGS
              and all(isinstance(w, dict) and set(w) == {"code", "name", "detail"}
                      and w["code"] in preflight.CODES for w in warnings),
              f"{case}: warnings is a list of {{code, name, detail}}")
        for w in warnings or []:  # fixture names only (no user files here)
            print(f"   WARNING {case}: {w.get('code')} {w.get('name')!r} {w.get('detail')!r}", flush=True)
    return job.state, (zipfile.ZipFile(out) if os.path.isfile(out) else None)


def check_thumb(job: jq.Job, case: str) -> None:
    """out/thumb.jpg: a JPEG of at most 320 x 320 pixels and 200 KB."""
    path = job.p("out", "thumb.jpg")
    check(os.path.isfile(path), f"{case}: out/thumb.jpg exists")
    if not os.path.isfile(path):
        return
    from PIL import Image
    size = os.path.getsize(path)
    with Image.open(path) as im:
        fmt, dims = im.format, im.size
    print(f"   THUMB {case}: {dims[0]}x{dims[1]} {size} bytes", flush=True)
    check(fmt == "JPEG" and size <= 200 * 1024 and max(dims) <= 320,
          f"{case}: thumbnail is a JPEG within 320 px and 200 KB")


def describe(label: str, data: bytes) -> None:
    """Print a fixture binary's slices, dependencies and rpaths (our own parser), for the CI log."""
    slices = preflight.parse_macho(data) or []
    print(f"   FIXTURE {label}: {len(data)} bytes, slices={[s.arch for s in slices]}", flush=True)
    ms = preflight.main_slice(slices)
    if ms is not None:
        print(f"   FIXTURE {label}: deps={ms.deps} rpaths={ms.rpaths} cryptid={ms.cryptid}", flush=True)


def arm64_slice(data: bytes) -> bytes:
    """The fixture's arm64 slice as a thin file (an arm64e-only fixture is relabelled arm64)."""
    from test_preflight import set_subtype, thin_slice
    try:
        return thin_slice(data, "arm64")
    except ValueError:
        return set_subtype(thin_slice(data, "arm64e"), 0)


def with_missing_dep(thin: bytes, dep: str) -> bytes:
    """The thin dylib plus a load command for `dep` (in the header padding; LIEF when no room)."""
    from test_preflight import add_dylib_load
    out = add_dylib_load(thin, dep)
    if out is not None:
        return out
    import lief
    tmp = os.path.join(ROOT, "lief-in.dylib")
    with open(tmp, "wb") as f:
        f.write(thin)
    b = lief.parse(tmp)
    b.add_library(dep)
    b.write(tmp + ".out")
    with open(tmp + ".out", "rb") as f:
        out = f.read()
    os.remove(tmp)
    os.remove(tmp + ".out")
    return out


def warning_codes(job: jq.Job) -> list:
    return [(w.get("code"), w.get("name"), w.get("detail")) for w in job.status.get("warnings") or []]


def load_commands(z: zipfile.ZipFile) -> list[str]:
    tmp = os.path.join(ROOT, "x")
    shutil.rmtree(tmp, ignore_errors=True)
    z.extract("Payload/Test.app/Test", tmp)
    import lief
    b = lief.parse(os.path.join(tmp, "Payload/Test.app/Test"))
    libs = [lib.name for lib in b.libraries] if b else []
    shutil.rmtree(tmp, ignore_errors=True)
    return libs


def main() -> None:
    os.makedirs(JOBS, exist_ok=True)

    print("== native pieces", flush=True)
    import lief
    check(lief.parse(MAIN_BIN) is not None, "lief.parse works (no segfault)")
    for tool in ("lipo", "otool", "ldid", "install_name_tool"):
        p = subprocess.run([f"{TOOLS}/{tool}"] + (["-info", MAIN_BIN] if tool == "lipo" else []),
                           capture_output=True, text=True)
        check("error while loading shared libraries" not in (p.stdout + p.stderr), f"{tool} starts")

    print("== fixtures", flush=True)
    for label, path in (("main", MAIN_BIN), ("dylib", DYLIB)):
        with open(path, "rb") as f:
            describe(label, f.read())

    print("== job 1: dylib + every common option", flush=True)
    job = new_job(options={"name": "Patched", "version": "2.0", "bundle_id": "com.example.patched",
                           "min_os": "15.0", "fakesign": True, "thin": True, "no_watch": True,
                           "remove_supported_devices": True, "enable_documents": True})
    shutil.copy(DYLIB, job.p("in", "Tweak.dylib"))
    job.spec["files"] = ["Tweak.dylib"]
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 1")
    check(state == jq.DONE and z is not None, "job 1 done with an .ipa")
    if z:
        names = z.namelist()
        info = plistlib.loads(z.read("Payload/Test.app/Info.plist"))
        check(info.get("CFBundleDisplayName") == "Patched" or info.get("CFBundleName") == "Patched", "name")
        check(info.get("CFBundleShortVersionString") == "2.0", "version")
        check(info.get("CFBundleIdentifier") == "com.example.patched", "bundle id")
        check(info.get("MinimumOSVersion") == "15.0", "minimum iOS")
        check(info.get("UIFileSharingEnabled") is True, "documents enabled")
        check("UISupportedDevices" not in info, "device list removed")
        check(not any(n.startswith("Payload/Test.app/Watch/") for n in names), "watch app removed")
        check(any(n.endswith("/Tweak.dylib") for n in names), "dylib copied into the app")
        check(any(lib.endswith("Tweak.dylib") for lib in load_commands(z)), "dylib load command inserted")
    check(not os.path.exists(job.p("in")), "inputs deleted")
    check(not os.path.exists(job.p("out", "thumb.jpg")), "job 1: no icon, no thumbnail")

    print("== job 2: .deb tweak", flush=True)
    job = new_job(options={})
    make_deb(job.p("in", "tweak.deb"))
    job.spec["files"] = ["tweak.deb"]
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 2")
    check(state == jq.DONE and z is not None, "job 2 done with an .ipa")
    if z:
        check(any(n.endswith("/DebTweak.dylib") for n in z.namelist()), "dylib from the .deb copied")
        check(any(lib.endswith("DebTweak.dylib") for lib in load_commands(z)), "load command from the .deb inserted")

    for comp in ("xz", "lzma", "zst", "bz2"):
        print(f"== job 2-{comp}: .deb with data.tar.{comp}", flush=True)
        job = new_job(options={})
        make_deb(job.p("in", f"tweak-{comp}.deb"), comp=comp, dylib_name=f"Tweak{comp.upper()}.dylib")
        job.spec["files"] = [f"tweak-{comp}.deb"]
        job.save_spec()
        run.process(job)
        state, z = result(job, f"job 2-{comp}")
        check(state == jq.DONE and z is not None, f"job 2-{comp} done with an .ipa")
        if z:
            check(any(lib.endswith(f"Tweak{comp.upper()}.dylib") for lib in load_commands(z)),
                  f"load command from the data.tar.{comp} .deb inserted")

    print("== job 2-empty: .deb with nothing to inject fails clearly", flush=True)
    job = new_job(options={})
    make_deb(job.p("in", "empty.deb"), comp="gz", dylib_name=None)
    job.spec["files"] = ["empty.deb"]
    job.save_spec()
    run.process(job)
    job.reload()
    check(job.state == jq.FAILED and job.status.get("reason") == "nothing_injected",
          "a .deb with nothing injectable fails with reason nothing_injected")

    print("== job 3: icon", flush=True)
    job = new_job(options={})
    from PIL import Image
    Image.new("RGB", (1024, 1024), (30, 120, 200)).save(job.p("in", "icon.png"))
    job.spec["icon"] = "icon.png"
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 3")
    check(state == jq.DONE and z is not None, "job 3 done with an .ipa")
    if z:
        check(any(n.endswith("60x60@2x.png") for n in z.namelist()), "icon files added")
    check_thumb(job, "job 3")

    print("== job 5: advanced options (plist merge, entitlements, compression 1, ignore encryption)", flush=True)
    from common import plistcheck
    job = new_job(options={"compress": 1, "ignore_encrypted": True})
    with open(job.p("in", "merge.plist"), "wb") as f:
        f.write(plistcheck.canonical_xml({"CFBundleURLTypes": [{"CFBundleURLSchemes": ["ipabote2e"]}]}))
    with open(job.p("in", "app.entitlements"), "wb") as f:
        f.write(plistcheck.canonical_xml({"com.apple.security.application-groups": ["group.ipabot.e2e"]}))
    job.spec.update(plist="merge.plist", entitlements="app.entitlements")
    job.save_spec()
    argv = run.build_command(job)
    check("-l" in argv and argv[argv.index("-l") + 1].endswith("/merge.plist"), "argv has -l merge.plist")
    check("-x" in argv and argv[argv.index("-x") + 1].endswith("/app.entitlements"), "argv has -x app.entitlements")
    check("--ignore-encrypted" in argv and argv[argv.index("-c") + 1] == "1", "argv has --ignore-encrypted and -c 1")
    run.process(job)
    state, z = result(job, "job 5")
    check(state == jq.DONE and z is not None, "job 5 done with an .ipa")
    check(job.status.get("reason") == "ok" and isinstance(job.status.get("started"), float), "status has reason and started")
    if z:
        info = plistlib.loads(z.read("Payload/Test.app/Info.plist"))
        schemes = [x for t in info.get("CFBundleURLTypes", []) for x in t.get("CFBundleURLSchemes", [])]
        check("ipabote2e" in schemes, "Info.plist merge applied")
        tmp = os.path.join(ROOT, "x5")
        shutil.rmtree(tmp, ignore_errors=True)
        z.extract("Payload/Test.app/Test", tmp)
        ents = subprocess.run([f"{TOOLS}/ldid", "-e", os.path.join(tmp, "Payload/Test.app/Test")],
                              capture_output=True, text=True).stdout
        shutil.rmtree(tmp, ignore_errors=True)
        check("group.ipabot.e2e" in ents, "entitlements applied")

    print("== job 6: game settings merged with the user's plist, CgBI icon as the thumbnail", flush=True)
    from test_thumb import cgbi_png, pattern  # stdlib-only helper next to this file
    icon = cgbi_png(120, 120, pattern(120, 120))
    job = new_job(extra_info={"CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["AppIcon60x60"]}}},
                  files={"Payload/Test.app/AppIcon60x60@2x.png": icon},
                  options={"promotion": True, "game_mode": True, "full_screen": True})
    with open(job.p("in", "merge.plist"), "wb") as f:
        f.write(plistcheck.canonical_xml({"UIRequiresFullScreen": False,
                                          "CFBundleURLTypes": [{"CFBundleURLSchemes": ["ipabotgame"]}]}))
    job.spec.update(plist="merge.plist")
    job.save_spec()
    argv = run.build_command(job)
    check(argv.count("-l") == 1 and argv[argv.index("-l") + 1].endswith("/game-merge.plist"),
          "argv has exactly one -l, the merged game plist")
    run.process(job)
    state, z = result(job, "job 6")
    check(state == jq.DONE and z is not None, "job 6 done with an .ipa")
    if z:
        info = plistlib.loads(z.read("Payload/Test.app/Info.plist"))
        check(info.get("CADisableMinimumFrameDurationOnPhone") is True, "ProMotion key set")
        check(info.get("GCSupportsGameMode") is True, "Game Mode key set")
        check(info.get("UIRequiresFullScreen") is False, "the user's merge.plist wins over a toggle")
        schemes = [x for t in info.get("CFBundleURLTypes", []) for x in t.get("CFBundleURLSchemes", [])]
        check("ipabotgame" in schemes, "the user's other plist keys still merged")
    check_thumb(job, "job 6")

    print("== job 7: injected dylib needs a library that is not in the app -> missing_dep", flush=True)
    with open(DYLIB, "rb") as f:
        arm = arm64_slice(f.read())
    needs = with_missing_dep(arm, "@rpath/Missing.framework/Missing")
    describe("needs", needs)
    parsed = preflight.main_slice(preflight.parse_macho(needs) or [])
    check(parsed is not None and ("@rpath/Missing.framework/Missing", False) in parsed.deps,
          "fixture: the extra load command is there")
    job = new_job(options={"thin": True})
    with open(job.p("in", "Needs.dylib"), "wb") as f:
        f.write(needs)
    job.spec["files"] = ["Needs.dylib"]
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 7")
    check(state == jq.DONE, "job 7 done (a check never fails a job)")
    check(any(c == "missing_dep" and n.endswith("Needs.dylib") and "Missing.framework" in d
              for c, n, d in warning_codes(job)), "job 7: missing_dep for Needs.dylib")

    print("== job 8: fat arm64 + arm64e dylib with Thin off -> arm64e", flush=True)
    from test_preflight import ARM64E_SUB, fat_macho, set_subtype
    fat = fat_macho([arm, set_subtype(arm, ARM64E_SUB)])
    check([s.arch for s in preflight.parse_macho(fat) or []] == ["arm64", "arm64e"],
          "fixture: fat file has arm64 and arm64e slices")
    job = new_job(options={})
    with open(job.p("in", "Fat.dylib"), "wb") as f:
        f.write(fat)
    job.spec["files"] = ["Fat.dylib"]
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 8")
    check(state == jq.DONE, "job 8 done")
    check(any(c == "arm64e" and n.endswith("Fat.dylib") for c, n, _ in warning_codes(job)),
          "job 8: arm64e for Fat.dylib")

    print("== job 8e: arm64e-only dylib with Thin on -> arm64e (Thin can't thin it)", flush=True)
    only_e = set_subtype(arm, ARM64E_SUB)
    check([s.arch for s in preflight.parse_macho(only_e) or []] == ["arm64e"],
          "fixture: arm64e-only file")
    job = new_job(options={"thin": True})
    with open(job.p("in", "OnlyE.dylib"), "wb") as f:
        f.write(only_e)
    job.spec["files"] = ["OnlyE.dylib"]
    job.save_spec()
    run.process(job)
    state, z = result(job, "job 8e")
    check(state == jq.DONE, "job 8e done")
    check(any(c == "arm64e" and n.endswith("OnlyE.dylib") and d == preflight.ARM64E_ONLY
              for c, n, d in warning_codes(job)), "job 8e: arm64e (no arm64 build) for OnlyE.dylib")

    print("== job 9: a clean job adds no warnings", flush=True)
    job = new_job(options={"name": "Clean"})
    # The test app's main binary is a cyan fixture; whatever it carries itself is the baseline.
    baseline, complete = preflight.scan(job.p("in", "app.ipa"))
    print(f"   baseline: {[(w['code'], w['name'], w['detail']) for w in baseline]}", flush=True)
    check(complete and all(w["name"] == "Test" for w in baseline),
          "job 9: the baseline only concerns the fixture main binary")
    run.process(job)
    state, z = result(job, "job 9")
    check(state == jq.DONE, "job 9 done")
    check(job.status.get("warnings") == baseline, "job 9: no warnings beyond the baseline")

    print("== job 4: hostile .ipa is rejected before cyan", flush=True)
    job = jq.create(JOBS, 1, 1)
    with zipfile.ZipFile(job.p("in", "app.ipa"), "w") as z:
        z.writestr("Payload/Test.app/Info.plist", b"x")
        z.writestr("Payload/../../escape", b"x")
    job.spec.update(ipa="app.ipa")
    job.save_spec()
    run.process(job)
    job.reload()
    show_timings("job 4", job)
    check(job.state == jq.FAILED and job.status.get("error") == "rejected before patching", "traversal rejected")
    check("warnings" not in job.status, "a failed job has no warnings")
    check(job.status.get("reason") == "rejected" and "check" in (job.status.get("timings") or {})
          and "progress" not in job.status, "rejected job has reason and check time, no progress")

    print(f"== {'ALL PASS' if failures == 0 else f'{failures} FAILED'}", flush=True)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
