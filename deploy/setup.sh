#!/usr/bin/env bash
# Pulls and starts ipabot on the server. Run as root by the deploy job:
#   printf '%s\n%s\n' <registry-user> <registry-token> | /opt/ipabot/setup.sh <image-tag>
# The registry login on stdin is optional (public images need none).
#
# Touches only /opt/ipabot, the `ipabot` compose project and images named
# ghcr.io/wacns-ai/ipabot-* (and the older, locally built ipabot-*). It never runs
# server-wide prune commands and never touches the kingshot project.
set -euo pipefail

TAG="${1:?usage: setup.sh <image-tag>}"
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

echo "== jobs folder"
install -d -m 700 -o 101 -g 101 "$DIR/jobs"

echo "== pull $TAG"
sed -i '/^IMAGE_TAG=/d' .env
echo "IMAGE_TAG=$TAG" >> .env
# One image at a time: parallel pulls raced inside containerd on a shared blob.
for svc in telegram-bot-api bot worker; do
  compose pull --quiet "$svc"
done

echo "== start"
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
