#!/usr/bin/env bash
set -euo pipefail

[[ ${SSH_ORIGINAL_COMMAND:-} =~ ^([0-9a-f]{40})\ (bot|all)\ ([0-9]+)$ ]] || exit 64
commit=${BASH_REMATCH[1]}
scope=${BASH_REMATCH[2]}
artifact=${BASH_REMATCH[3]}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

# Only load an image produced by this repository's deployment workflow.
api=https://api.github.com/repos/kurumihere/soul-search/actions
curl -fsS --retry 2 --max-time 20 "$api/artifacts/$artifact" > "$work/artifact.json"
python3 - "$work" "$commit" "$scope" "$api" <<'PY'
import json
import sys
import urllib.request
from pathlib import Path

work, commit, scope, api = sys.argv[1:]
artifact = json.loads((Path(work) / "artifact.json").read_text())
run_id = int(artifact["workflow_run"]["id"])
with urllib.request.urlopen(f"{api}/runs/{run_id}", timeout=20) as response:
    run = json.load(response)
if (run["path"] != ".github/workflows/deploy.yml" or run["event"] != "workflow_dispatch"
        or run["head_branch"] != "master" or run["head_sha"] != commit
        or artifact["expired"] or artifact["name"] != f"{scope}.tar.gz"):
    raise SystemExit("Unexpected deployment artifact")
algorithm, digest = artifact["digest"].split(":")
if algorithm != "sha256" or len(bytes.fromhex(digest)) != 32:
    raise SystemExit("Invalid image digest")
(Path(work) / "checksum").write_text(f"{digest}  images.tar.gz\n")
PY

cd "$work"
# Bound disk usage even if the SSH stream never ends.
timeout 300 head -c 512M > images.tar.gz
sha256sum --check checksum
exec 9>/run/lock/soul-search-deploy.lock
flock -w 120 9
git init --quiet
git fetch --quiet --depth=1 https://github.com/kurumihere/soul-search.git refs/heads/master
[[ $(git rev-parse FETCH_HEAD) == "$commit" ]] || { echo "Expected current master" >&2; exit 65; }
git archive "$commit" Dockerfile .dockerignore requirements.txt src compose.yaml telegram-api/Dockerfile deploy/install-release.sh | tar -xf -
bash deploy/install-release.sh "$work" "$commit" "$scope"
