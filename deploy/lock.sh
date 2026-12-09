#!/usr/bin/env bash
# Regenerates bot/requirements.lock and worker/requirements.lock: exact versions
# and sha256 hashes of the linux/aarch64 CPython 3.13 wheels. Run from the repo root.
set -euo pipefail
gen() {  # gen <out-file> <requirement>...
  local out=$1; shift
  local d; d=$(mktemp -d)
  python3 -m pip download -q --only-binary=:all: --python-version 3.13 \
    --platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 \
    --platform manylinux2014_aarch64 --platform any -d "$d" "$@"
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
gen bot/requirements.lock aiogram==3.34.0
gen worker/requirements.lock lief==0.15.1 pillow==13.0.0
