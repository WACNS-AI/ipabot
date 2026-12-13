#!/usr/bin/env bash
# Local check on Linux / WSL: unit tests and the bot smoke test, in a git-ignored .venv.
#   bash scripts/check.sh
# Needs python3 (3.11+) with the venv module (Debian/Ubuntu: apt install python3-venv).
#
# Exit codes:
#   0  everything passed
#   1  a test failed, or the venv could not be set up
#   3  PARTIAL: python3 cannot make a venv (no venv/ensurepip) and has no aiogram, so only the
#      stdlib unit tests ran (UI tests skip themselves, the smoke test did not run)
set -uo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO" || exit 1
AIOGRAM="aiogram==3.34.0"
PY3=${PYTHON:-python3}
export PYTHONIOENCODING=utf-8

command -v "$PY3" >/dev/null || { echo "check: FAILED - $PY3 not found"; exit 1; }
"$PY3" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "check: FAILED - Python 3.11+ needed"; exit 1; }

# In WSL the repo folder may be shared with Windows, whose .venv has Scripts/ and no bin/.
# Never re-create over it (that would rewrite its pyvenv.cfg); keep a POSIX venv inside it.
VENV="$REPO/.venv"
if [[ -d "$VENV" && ! -x "$VENV/bin/python" ]]; then
  VENV="$REPO/.venv/posix"
fi
PY="$VENV/bin/python"

has_aiogram() { "$1" -c 'import aiogram, sys; sys.exit(0 if aiogram.__version__ == "3.34.0" else 1)' 2>/dev/null; }

partial=""
if [[ ! -x "$PY" ]]; then
  if "$PY3" -c 'import venv, ensurepip' 2>/dev/null; then
    echo "== creating $(realpath --relative-to="$REPO" "$VENV" 2>/dev/null || echo "$VENV")"
    "$PY3" -m venv "$VENV" || { echo "check: FAILED - could not create the venv"; exit 1; }
  elif has_aiogram "$PY3"; then
    PY="$PY3"   # no venv module, but this python already has the right aiogram
  else
    PY="$PY3"
    partial="python3 has no venv/ensurepip and no aiogram (apt install python3-venv)"
  fi
fi

if [[ -z "$partial" ]] && ! has_aiogram "$PY"; then
  echo "== installing $AIOGRAM"
  "$PY" -m pip install --quiet --disable-pip-version-check "$AIOGRAM" \
    || { echo "check: FAILED - pip install aiogram"; exit 1; }
fi

echo "== unit tests"
"$PY" -m unittest discover -s tests -t .
unit=$?

if [[ -n "$partial" ]]; then
  if [[ $unit -ne 0 ]]; then
    echo "check: FAILED (unit FAIL; smoke not run: $partial)"
    exit 1
  fi
  echo "check: PARTIAL (unit ok with $("$PY" -V 2>&1), UI tests skipped, smoke NOT run: $partial)"
  exit 3
fi

echo "== bot smoke test"
"$PY" tests/smoke_bot.py .
smoke=$?

st() { [[ $1 -eq 0 ]] && echo ok || echo FAIL; }
if [[ $unit -eq 0 && $smoke -eq 0 ]]; then
  echo "check: PASS (unit ok, smoke ok)"
  exit 0
fi
echo "check: FAILED (unit $(st $unit), smoke $(st $smoke))"
exit 1
