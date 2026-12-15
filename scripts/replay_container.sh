#!/usr/bin/env bash
# Start the built image with the replay's own config, on a free port, and send it the recorded live requests.
#
#   scripts/replay_container.sh [IMAGE]     # make replay builds the image first
#
# The container has compose.yml's hardening, its own name and a port Docker
# picks, so a simulator already running on 8020 is left alone.
set -euo pipefail

image="${1:-aifoundry-simulator:latest}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$(mktemp -d)"
container=""

# shellcheck disable=SC2329 # called by the trap
cleanup() {
  local status=$?
  if [[ -n "$container" ]]; then
    [[ $status -eq 0 ]] || docker logs --tail 20 "$container" >&2 || true
    docker rm --force "$container" >/dev/null
  fi
  rm -rf "$work"
}
trap cleanup EXIT

cd "$root"
python="${PYTHON:-uv run --extra dev python}"
$python scripts/live_replay.py --write-config "$work/foundry.json"
# The image runs as another user, and mktemp's folder is private.
chmod 755 "$work"
chmod 644 "$work/foundry.json"

container="$(docker run --detach --init --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,nodev --security-opt no-new-privileges:true --cap-drop ALL \
  --publish 127.0.0.1::8000 \
  --volume "$work/foundry.json:/config/foundry.json:ro" \
  --env AIFOUNDRY_CONFIG_PATH=/config/foundry.json \
  "$image")"
address="http://$(docker port "$container" 8000/tcp | head -n 1)"

for _ in $(seq 1 50); do
  if curl --silent --fail --max-time 2 "$address/foundry/health" >/dev/null; then
    $python scripts/live_replay.py "$address"
    exit
  fi
  sleep 0.2
done
echo "$image did not become healthy at $address" >&2
exit 1
