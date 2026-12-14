#!/usr/bin/env bash
# Pulls and starts ipabot on the server. Run as root by the deploy job:
#   printf '%s\n%s\n' <registry-user> <registry-token> | /opt/ipabot/setup.sh <image-tag>
# The registry login on stdin is optional (public images need none).
# By hand, to skip the wait for running jobs (sudo drops a FORCE=1 put before it):
#   sudo /opt/ipabot/setup.sh <image-tag> --force     or     sudo FORCE=1 /opt/ipabot/setup.sh <image-tag>
#
# Touches only /opt/ipabot, the `ipabot` compose project and images named
# ghcr.io/wacns-ai/ipabot-* (and the older, locally built ipabot-*). It never runs
# server-wide prune commands and never touches the kingshot project.
set -euo pipefail

TAG="${1:?usage: setup.sh <image-tag> [--force]}"
case "${2:-}" in
  "") ;;
  --force) FORCE=1 ;;
  *) echo "usage: setup.sh <image-tag> [--force]" >&2; exit 1 ;;
esac
DIR=/opt/ipabot
PROJECT=ipabot
REGISTRY=ghcr.io/wacns-ai
KEEP_IMAGES=3
HEALTH_URL="https://kingshot.wacns.com/healthz"

[[ "$TAG" =~ ^sha-[0-9a-f]{7,40}$ ]] || { echo "bad image tag: $TAG" >&2; exit 1; }
[[ "$(uname -m)" == "aarch64" ]] || { echo "expected an aarch64 server" >&2; exit 1; }

cd "$DIR"
[[ -f .env ]] || { echo "$DIR/.env is missing" >&2; exit 1; }
chmod 600 .env

# A private, throwaway Docker config: the login below never touches root's own
# ~/.docker/config.json, which the website's deploy uses.
DOCKER_CONFIG=$(mktemp -d)
export DOCKER_CONFIG
trap 'rm -rf "$DOCKER_CONFIG"' EXIT
REG_USER="" REG_TOKEN=""
if [[ ! -t 0 ]]; then
  read -r REG_USER || true
  read -r REG_TOKEN || true
fi
if [[ -n "$REG_TOKEN" ]]; then
  printf '%s' "$REG_TOKEN" | docker login ghcr.io -u "$REG_USER" --password-stdin >/dev/null
  echo "logged in to ghcr.io (temporary)"
fi
unset REG_TOKEN

compose() { docker compose -p "$PROJECT" -f "$DIR/compose.yml" --env-file "$DIR/.env" "$@"; }

echo "== jobs and state folders"
install -d -m 700 -o 101 -g 101 "$DIR/jobs"
install -d -m 700 -o 101 -g 101 "$DIR/state"

# The worker finishes its current job on SIGTERM, so its stop grace and the drain below both
# follow JOB_TIMEOUT_SEC (the deploy may override it) plus a minute of slack.
JOB_TIMEOUT=$(sed -n 's/^JOB_TIMEOUT_SEC=\([0-9][0-9]*\)$/\1/p' .env | tail -n 1)
JOB_TIMEOUT=${JOB_TIMEOUT:-600}
GRACE=$((10#$JOB_TIMEOUT + 60))

echo "== pull $TAG"
sed -i '/^IMAGE_TAG=/d; /^WORKER_STOP_GRACE=/d' .env
echo "IMAGE_TAG=$TAG" >> .env
echo "WORKER_STOP_GRACE=${GRACE}s" >> .env
# One image at a time: parallel pulls raced inside containerd on a shared blob.
for svc in telegram-bot-api bot worker; do
  compose pull --quiet "$svc"
done

# Busy: queued or running jobs, and done jobs whose result the bot is still uploading (it deletes
# the job folder once delivered). Matches status.json as common/jobqueue.py writes it (json.dump
# default separators, a space after the colon).
count_busy() {
  local n=0 f
  for f in "$DIR"/jobs/*/status.json; do
    [[ -f "$f" ]] || continue
    if grep -qE '"state": "(queued|running)"' "$f"; then
      n=$((n + 1))
    elif grep -q '"state": "done"' "$f" && [[ -f "${f%/status.json}/out/patched.ipa" ]]; then
      n=$((n + 1))
    fi
  done
  echo "$n"
}

echo "== wait for running jobs (at most ${GRACE} s; --force or FORCE=1 skips the wait)"
busy=0
if [[ -n "${FORCE:-}" ]]; then
  echo "FORCE set: not waiting"
else
  for _ in $(seq 1 $(( (GRACE + 4) / 5 ))); do
    busy=$(count_busy)
    [[ $busy -eq 0 ]] && break
    echo "waiting for $busy job(s) to finish"
    sleep 5
  done
  busy=$(count_busy)
  if [[ $busy -gt 0 ]]; then
    echo "!! drain gave up with $busy job(s) still busy: the worker finishes its current job before it restarts (up to ${GRACE} s), queued jobs run after the restart, and a result being uploaded is sent again"
  fi
fi
echo "note: jobs still being set up (staging) are reset by the restart; their owners send the .ipa again"

echo "== start (a job still running delays the worker's restart by up to ${GRACE} s while it finishes)"
compose up -d --remove-orphans

echo "== check containers"
ok=0
for _ in $(seq 1 12); do
  sleep 5
  running=$(compose ps --status running --services | sort | tr '\n' ' ')
  if [[ "$running" == "bot telegram-bot-api worker " ]]; then ok=1; break; fi
done
compose ps
if [[ $ok -ne 1 ]]; then
  echo "!! not all three ipabot containers are running" >&2
  compose logs --tail 40 bot worker >&2 || true
  exit 1
fi

echo "== check the website is still healthy"
if ! curl -fsS --max-time 15 "$HEALTH_URL" | grep -q '"db":"ok"'; then
  echo "!! the website health check failed. Not touching it: tell the owner." >&2
  exit 2
fi
echo "website ok"

echo "== remove old ipabot images (keep newest $KEEP_IMAGES)"
for repo in "$REGISTRY/ipabot-bot" "$REGISTRY/ipabot-worker"; do
  docker image ls "$repo" --format '{{.CreatedAt}}\t{{.Tag}}' \
    | sort -r | cut -f2 | tail -n +$((KEEP_IMAGES + 1)) \
    | while read -r old; do
        [[ -n "$old" && "$old" != "$TAG" ]] && docker image rm "$repo:$old" || true
      done
done
# Images built on the server by the first version of this deploy, and its source copy.
for repo in ipabot-bot ipabot-worker; do
  docker image ls "$repo" --format '{{.Tag}}' | while read -r old; do
    [[ -n "$old" ]] && docker image rm "$repo:$old" >/dev/null 2>&1 || true
  done
done
rm -rf "$DIR/src" "$DIR/src.new"

echo "== done: $TAG"
