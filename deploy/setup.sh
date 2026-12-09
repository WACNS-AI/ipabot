#!/usr/bin/env bash
# Builds and starts ipabot on the server. Run as root from the deploy job:
#   /opt/ipabot/setup.sh <image-tag> <source-tarball>
#
# Touches only /opt/ipabot, the `ipabot` compose project and images named
# ipabot-bot / ipabot-worker. It never runs server-wide prune commands and never
# touches the kingshot project.
set -euo pipefail

TAG="${1:?usage: setup.sh <image-tag> <source-tarball>}"
SRC_TGZ="${2:?usage: setup.sh <image-tag> <source-tarball>}"
DIR=/opt/ipabot
PROJECT=ipabot
KEEP_IMAGES=3
HEALTH_URL="https://kingshot.wacns.com/healthz"

[[ "$TAG" =~ ^sha-[0-9a-f]{7,40}$ ]] || { echo "bad image tag: $TAG" >&2; exit 1; }
[[ "$(uname -m)" == "aarch64" ]] || { echo "expected an aarch64 server" >&2; exit 1; }

cd "$DIR"
[[ -f .env ]] || { echo "$DIR/.env is missing" >&2; exit 1; }
chmod 600 .env

compose() { docker compose -p "$PROJECT" -f "$DIR/compose.yml" --env-file "$DIR/.env" "$@"; }

echo "== jobs folder"
install -d -m 700 -o 101 -g 101 "$DIR/jobs"

echo "== source"
rm -rf "$DIR/src.new"
mkdir -p "$DIR/src.new"
tar -xzf "$SRC_TGZ" -C "$DIR/src.new"
rm -f "$SRC_TGZ"
rm -rf "$DIR/src"
mv "$DIR/src.new" "$DIR/src"

echo "== build $TAG (low priority, so the website keeps its processor time)"
for part in bot worker; do
  nice -n 15 docker build --platform linux/arm64 \
    -t "ipabot-$part:$TAG" -f "$DIR/src/$part/Dockerfile" "$DIR/src"
done

echo "== start"
sed -i '/^IMAGE_TAG=/d' .env
echo "IMAGE_TAG=$TAG" >> .env
compose pull telegram-bot-api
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
for repo in ipabot-bot ipabot-worker; do
  docker image ls "$repo" --format '{{.CreatedAt}}\t{{.Tag}}' \
    | sort -r | cut -f2 | tail -n +$((KEEP_IMAGES + 1)) \
    | while read -r old; do
        [[ -n "$old" && "$old" != "$TAG" ]] && docker image rm "$repo:$old" || true
      done
done

echo "== done: $TAG"
