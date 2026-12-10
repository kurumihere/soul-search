#!/usr/bin/env bash
set -euo pipefail

cd /opt/soul-search
exec 9>/run/lock/soul-search-deploy.lock
flock -w 120 9
tar -xf -

docker compose up -d --no-deps --build --wait --wait-timeout 30 bot
for attempt in $(seq 1 30); do
  if docker compose logs --tail=80 --no-color bot | grep -F 'Listening for private messages'; then
    exit 0
  fi
  sleep 1
done
echo 'Bot did not start listening for messages' >&2
exit 1
