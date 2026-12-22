#!/usr/bin/env bash
# Single-session trial only. The client sets cwd, BM25_TRIAL_BINARY and XDG_CACHE_HOME.
set -euo pipefail
: "${BM25_TRIAL_BINARY:?set an absolute path to the approved trial binary}"
: "${XDG_CACHE_HOME:?set an absolute path to the dedicated cache base}"
if [[ $EUID == 0 || $BM25_TRIAL_BINARY != /* || ! -x $BM25_TRIAL_BINARY ||
      $XDG_CACHE_HOME != /* || ! -d $XDG_CACHE_HOME ||
      $(stat -c '%u:%a' -- "$XDG_CACHE_HOME") != "$EUID:700" ]]; then
    echo "Check trial UID, binary and private cache base" >&2
    exit 1
fi
if (( $# > 1 )) || [[ $# == 1 && $1 != --sqlite-prune ]]; then
    echo "Usage: sqlite-trial.sh [--sqlite-prune]" >&2
    exit 1
fi
umask 077
ulimit -c 0
export BM25_DIFF_MODE=disk TOKIO_WORKER_THREADS=2
export BM25_SQLITE_TREE_MIB=3072 BM25_SQLITE_USER_MIB=8192
export BM25_SQLITE_FREE_MIB=128 BM25_SQLITE_LOCK_MS=2000 BM25_SQLITE_TIMEOUT_MS=120000
# A second invocation must fail while any process remains in this named scope.
exec systemd-run --user --scope --quiet --collect --unit=bm25trial.scope \
    -p MemoryMax=1G -p MemorySwapMax=0 -p CPUQuota=200% -p TasksMax=64 \
    /bin/bash -ec '
        group=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)
        if [[ $group != */bm25trial.scope || $(<"$group/memory.max") != 1073741824 ||
              $(<"$group/memory.swap.max") != 0 || $(<"$group/cpu.max") != "200000 100000" ||
              $(<"$group/pids.max") != 64 ]]; then
            echo "Trial cgroup limits unavailable or different" >&2
            exit 1
        fi
        exec "$@"
    ' bash "$BM25_TRIAL_BINARY" "$@"
