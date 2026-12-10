#!/usr/bin/env bash
set -euo pipefail

if (( $# != 0 )); then
  echo "usage: $0" >&2
  exit 64
fi

cd "$(dirname "$(readlink -f "$0")")"
source deploy/github-deployment.sh
commit=$(git rev-parse --verify HEAD)
host=${DEPLOY_HOST:-vps}

deploy_bot() {
  git archive "$commit" Dockerfile .dockerignore requirements.txt src |
    ssh -aT -o BatchMode=yes "$host" 'set -eu
      cd /opt/soul-search
      exec 9>/run/lock/soul-search-deploy.lock
      flock -w 120 9
      tar -xf -
      docker compose up -d --no-deps --build --wait --wait-timeout 30 bot
      for attempt in $(seq 1 30); do
        if docker compose logs --tail=80 --no-color bot | grep -F "Listening for private messages"; then
          exit 0
        fi
        sleep 1
      done
      echo "Bot did not start listening for messages" >&2
      exit 1'
}

printf 'Using local commit %s\n' "$commit"
record_deployment kurumihere/soul-search "$commit" production "" deploy_bot
