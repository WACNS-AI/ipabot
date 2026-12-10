#!/usr/bin/env bash
# Regenerates bot/requirements.lock and worker/requirements.lock: exact versions
# and sha256 hashes of the linux/aarch64 CPython 3.13 wheels. Run from the repo root.
set -euo pipefail
gen() {  # gen <out-file> <platform-args> <requirement>...
  local out=$1; shift
  local plats=$1; shift
  local d; d=$(mktemp -d)
  # shellcheck disable=SC2086
  python3 -m pip download -q --only-binary=:all: --python-version 3.13 $plats -d "$d" "$@"
  python3 - "$d" > "$out" <<'PY'
import hashlib, os, re, sys
d = sys.argv[1]
print("# Hash-pinned for linux/aarch64, CPython 3.13. Regenerate with deploy/lock.sh (see README).")
for f in sorted(os.listdir(d)):
    m = re.match(r"([A-Za-z0-9_.]+?)-([0-9][^-]*)-", f)
    h = hashlib.sha256(open(os.path.join(d, f), "rb").read()).hexdigest()
    print(f"{m.group(1).replace('_', '-').lower()}=={m.group(2)} --hash=sha256:{h}")
PY
  rm -rf "$d"
}
ANY="--platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 --platform manylinux2014_aarch64 --platform any"
gen bot/requirements.lock "$ANY" aiogram==3.34.0
# LIEF must be the manylinux_2_33 build: the manylinux2014 build of 0.15.1 segfaults on
# arm64. So LIEF and Pillow are locked separately and joined.
gen worker/requirements.lock "--platform manylinux_2_33_aarch64" lief==0.15.1
gen /tmp/ipabot-pillow.lock "$ANY" pillow==13.0.0
grep -v '^#' /tmp/ipabot-pillow.lock >> worker/requirements.lock && rm -f /tmp/ipabot-pillow.lock
