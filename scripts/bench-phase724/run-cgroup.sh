#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
binaries=$(realpath "${1:?Usage: bash run-cgroup.sh BINARIES OUTPUT [phase724|phase723] [81920|8192]}")
mkdir -p "${2:?Output directory required}"
output=$(realpath "$2")
variant=${3:-phase724}
files=${4:-81920}
image=${BM25_PHASE724_IMAGE:-rust-lint-extended@sha256:0342ea73139989c94b53f017f0caaecce55bc154a227ecf72633d47ad00f95f4}

options=(
    --pull=never --network=none --memory=512m --memory-swap=512m
    --user "$(id -u):$(id -g)" --entrypoint /usr/bin/python3
    --mount "type=bind,src=$repo,dst=/src,readonly"
    --mount "type=bind,src=$binaries,dst=/binaries,readonly"
    --mount "type=bind,src=$output,dst=/out"
)
command=(
    -B /src/scripts/bench-phase724/measure.py --suite cgroup --files "$files"
    --variant "$variant" --binaries /binaries --output /out
)
container=$(docker create "${options[@]}" "$image" "${command[@]}")
trap 'docker rm -f "$container" >/dev/null' EXIT
status=0
docker start --attach "$container" || status=$?
format='{"image_id":{{json .Image}},"state":{{json .State}},"memory":{{.HostConfig.Memory}},"memory_swap":{{.HostConfig.MemorySwap}}}'
docker inspect --format "$format" "$container" > "$output/docker-$variant.json"
exit "$status"
