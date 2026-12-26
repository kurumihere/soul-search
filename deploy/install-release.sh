#!/usr/bin/env bash
set -euo pipefail

release=${1:?Missing release directory}
commit=${2:?Missing commit}
scope=${3:?Missing scope}
[[ $scope == bot || $scope == all ]] || exit 64
cd /opt/soul-search
files=(Dockerfile .dockerignore requirements.txt src)
images=(bot)
services=(--no-deps bot)
if [[ $scope == all ]]; then
  files+=(compose.yaml telegram-api/Dockerfile)
  images+=(telegram-api)
  services=(slskd telegram-api bot)
  docker compose -f "$release/compose.yaml" --project-directory "$PWD" config --quiet
  docker compose -f "$release/compose.yaml" --project-directory "$PWD" pull slskd
fi

# Save the actual running image IDs before replacing the local Compose tags.
declare -A previous
for service in "${images[@]}"; do
  container=$(docker compose ps --all -q "$service")
  previous[$service]=$(docker inspect --format '{{.Image}}' "$container")
done
docker load -i "$release/images.tar.gz"
for service in "${images[@]}"; do
  docker image inspect "soul-search-$service:$commit" >/dev/null
  docker tag "${previous[$service]}" "soul-search-$service:previous"
done

start() {
  docker compose up -d --no-build --pull never --wait --wait-timeout 150 "${services[@]}"
}

backup=$(mktemp -d .rollback.XXXXXXXX)
mkdir "$backup/telegram-api"
rollback() {
  trap - EXIT INT TERM
  echo "Deployment failed, restoring previous release" >&2
  for path in "${files[@]}"; do
    if [[ -e "$backup/$path" ]]; then
      rm -rf -- "$path"
      mv "$backup/$path" "$path"
    fi
  done
  for service in "${images[@]}"; do
    docker tag "${previous[$service]}" "soul-search-$service:latest"
  done
  start || { echo "Rollback failed readiness checks" >&2; exit 2; }
  rm -rf -- "$backup"
  echo "Previous release restored" >&2
  exit 1
}
trap rollback EXIT
trap 'exit 1' INT TERM
for path in "${files[@]}"; do
  mv "$path" "$backup/$path"
  cp -a "$release/$path" "$path"
done
for service in "${images[@]}"; do
  docker tag "soul-search-$service:$commit" "soul-search-$service:latest"
  docker image rm "soul-search-$service:$commit" >/dev/null
done
start
trap - EXIT INT TERM
rm -rf -- "$backup"
echo "Deployed $commit ($scope)"
