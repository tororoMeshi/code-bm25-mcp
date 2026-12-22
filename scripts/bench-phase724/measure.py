#!/usr/bin/env python3
"""Measure the isolated SQLite prototype using the frozen Phase 6 benchmark fixtures."""

import argparse
import ctypes
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from build724 import HERE, REPO, bench
import verify

MARKERS = bench.MARKERS
DATA = REPO / "docs/benchmarks"
CGROUP = Path("/sys/fs/cgroup")
MIB = 1024 * 1024


def db_path(cache):
    paths = list(cache.glob("code-bm25-mcp/phase72[34]-sqlite-v[12]/*/active/index.sqlite"))
    if len(paths) > 1:
        raise ValueError(f"multiple active databases in {cache}")
    return next(iter(paths), None)


def publish(path, value):
    # Preserve observations already collected if a later request fails.
    temporary = path.with_suffix(".tmp")
    bench.phase722.write_json(temporary, value)
    temporary.replace(path)


def reference(size):
    prior = json.loads((DATA / f"phase7.2.3-data/phase6-{size}.json").read_text())
    expected = {}
    for run in prior["runs"]:
        if run["mode"] == "stock":
            for row in run["requests"]:
                bench.phase722.check_equal(expected, row["case"], row["result_sha256"])
    if set(expected) != {marker.decode() for marker in MARKERS}:
        raise ValueError(f"incomplete Phase 6 reference for {size} files")
    return expected


def cg_state():
    def pairs(name):
        return {key: int(value) for key, value in
                (line.split() for line in (CGROUP / name).read_text().splitlines())}

    return {
        "current": int((CGROUP / "memory.current").read_text()),
        "peak": int((CGROUP / "memory.peak").read_text()),
        "stat": pairs("memory.stat"),
        "events": pairs("memory.events"),
        "pids": int((CGROUP / "pids.current").read_text()),
    }


def command_output(command):
    return subprocess.check_output(command, text=True).strip()


def binary_paths(directory):
    return {name: (directory / name).resolve() for name in ("stock", "previous", "delta", "probe")}


def run_mode(work, size, fixture, mode, cases, directory, refs, *, profile=False,
             constrained=False, idle_seconds=None, cache_modes=False, save=None):
    root, metadata, paths, _, _, _, edit = fixture
    cache = work / mode
    cache.mkdir()
    trace = cache / "trace.ndjson"
    params = {"BM25_DIFF_TRACE": trace}
    backend = "stock" if mode == "stock" else "disk"
    binary = {"stock": "stock", "phase723": "previous", "phase724": "delta"}[mode]
    if profile:
        if mode == "phase723":
            params["BM25_DIFF_BASELINE"] = "1"
            binary = "delta"
        params["BM25_DIFF_PROFILE"] = "1"
    run = {"mode": mode, "requests": [], "query": bench.BENCH_QUERY, "fixture": metadata}
    if constrained:
        run["cgroup_start"] = cg_state()

    def save_checkpoint():
        if save is not None:
            save(run)

    def search(server, kind, cycle, *, include_disk=False):
        marker = MARKERS[cycle % len(MARKERS)]
        expected = size if kind == "initial" else int(kind in ("edit", "burst"))
        row = bench.request(server, backend, kind, refs, marker.decode(), trace,
                            marker, metadata["changed_file"], expected_changes=expected)
        row["cycle"] = cycle
        if constrained:
            row["cgroup"] = cg_state()
        if include_disk:
            row["disk"] = bench.database_stats(cache)
        run["requests"].append(row)
        save_checkpoint()

    with bench.start(directory[binary], root, cache, backend, **params) as server:
        run["ready_smaps_kib"] = bench.phase722.proc_memory(server.proc.pid)
        run["source_resident_before"] = bench.phase722.cache_sample(root, paths)
        for kind, cycle in cases:
            if kind in ("initial", "edit", "burst"):
                edit(MARKERS[cycle % len(MARKERS)])
            search(server, kind, cycle, include_disk=kind in ("initial", "edit"))
        if idle_seconds is not None:
            last_cycle = cases[-1][1]
            print(f"{size}/{mode}: {len(run['requests'])} requests, waiting {idle_seconds}s", flush=True)
            started = time.monotonic()
            time.sleep(idle_seconds)
            run["idle_seconds"] = time.monotonic() - started
            run["idle_smaps_kib"] = bench.phase722.proc_memory(server.proc.pid)
            if constrained:
                run["cgroup_idle"] = cg_state()
            run["idle_source_resident"] = bench.phase722.cache_sample(root, paths)
            run["idle_disk"] = bench.database_stats(cache)
            save_checkpoint()
            search(server, "resume", last_cycle, include_disk=True)
    if server.proc.returncode:
        raise ValueError(f"{mode} exited {server.proc.returncode}: {server.stderr}")
    run["exit_peak_rss_kib"] = server.usage.ru_maxrss
    if constrained:
        run["cgroup_server_exit"] = cg_state()

    if idle_seconds is not None and backend == "disk":
        with bench.start(directory[binary], root, cache, backend, **params) as restarted:
            search(restarted, "restart", last_cycle, include_disk=True)
        if restarted.proc.returncode:
            raise ValueError(f"{mode} restart exited {restarted.proc.returncode}")

    if cache_modes:
        from cache import evict

        db = db_path(cache)
        for state in ("warm", "cold"):
            if state == "cold":
                evict([db])
                evict([root / path for path in paths])
            run[f"{state}_disk_before"] = bench.database_stats(cache)
            run[f"{state}_source_before"] = bench.phase722.cache_sample(root, paths)
            with bench.start(directory[binary], root, cache, backend, **params) as restarted:
                search(restarted, f"restart_{state}", cases[-1][1], include_disk=True)
            if restarted.proc.returncode:
                raise ValueError(f"{mode} {state} restart exited {restarted.proc.returncode}")
    run["disk"] = bench.database_stats(cache)
    run["source_resident_after"] = bench.phase722.cache_sample(root, paths)
    if constrained:
        run["cgroup_end"] = cg_state()
    save_checkpoint()
    print(f"{size}/{mode}: {len(run['requests'])} requests completed", flush=True)
    return run


def suites(args, work, binaries):
    size = args.files
    output = args.output
    if args.suite == "quality":
        from boundaries import verify_boundaries

        with patch.object(verify, "MODES", ("stock", "disk")):
            verify.verify(work, output, {**binaries, "disk": binaries["delta"]})
        boundaries = work / "boundaries"
        boundaries.mkdir()
        publish(output / "boundaries.json", verify_boundaries(boundaries, binaries, db_path))
        return
    if args.suite == "churn":
        from boundaries import verify_churn_stats

        with patch.object(bench, "MODES", ("stock", "disk")):
            bench.churn_suite(work, output, {**binaries, "disk": binaries["delta"]}, 40)
        diagnostics = work / "diagnostics"
        diagnostics.mkdir()
        publish(output / "churn-stats.json", verify_churn_stats(diagnostics, binaries))
        return

    constrained = args.suite == "cgroup"
    if constrained:
        if (CGROUP / "memory.max").read_text().strip() != str(512 * MIB):
            raise ValueError("cgroup must have a 512 MiB memory.max")
        if (CGROUP / "memory.swap.max").read_text().strip() != "0":
            raise ValueError("cgroup must have swap disabled")
        publish(output / "cgroup-before-fixture.json", cg_state())
    fixture = bench.fixture_data(work, size)
    refs = reference(size)
    cases = [("initial", 0), *(("reuse", 0) for _ in range(4)), ("edit", 1)]
    modes = ("stock", "phase723", "phase724")
    if args.suite == "performance":
        for repetition in range(1, 3):
            folder = work / str(repetition)
            folder.mkdir()
            burst = args.performance_burst if repetition == 1 else 0
            additional = [("burst", cycle + 2) for cycle in range(burst)]
            last = (additional or cases)[-1][1]
            sequence = cases + additional + [("reuse", last)] * 5
            for mode in modes if repetition == 1 else reversed(modes):
                path = output / f"performance-{size}-{repetition}-{mode}.json"
                run_mode(folder, size, fixture, mode, sequence, binaries, refs,
                         save=lambda run: publish(path, run))
    elif args.suite == "profile":
        for mode in modes[1:]:
            path = output / f"profile-{size}-{mode}.json"
            run_mode(work, size, fixture, mode, cases + [("reuse", 1)] * 4, binaries, refs,
                     profile=True, cache_modes=True, save=lambda run: publish(path, run))
    elif args.suite == "idle":
        if args.idle_mode == "phase724":
            cases += [("burst", cycle + 2) for cycle in range(40)]
        path = output / f"idle-{size}-{args.idle_mode}.json"
        run_mode(work, size, fixture, args.idle_mode, cases, binaries, refs,
                 idle_seconds=300, save=lambda run: publish(path, run))
    elif constrained:
        path = output / f"cgroup-{size}-{args.variant}.json"
        sequence = cases + [("burst", cycle + 2) for cycle in range(40)]
        run = run_mode(work, size, fixture, args.variant, sequence, binaries, refs,
                       constrained=True, idle_seconds=300, save=lambda run: publish(path, run))
        start = json.loads((output / "cgroup-before-fixture.json").read_text())
        end = run["cgroup_end"]
        end["event_deltas"] = {key: value - start["events"].get(key, 0)
                               for key, value in end["events"].items()}
        publish(path, run)
        if any(end["event_deltas"].get(key, 0) for key in ("oom", "oom_kill", "oom_group_kill")):
            raise ValueError("dedicated cgroup observed an OOM event")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--binaries", required=True, type=Path)
    parser.add_argument("--scratch", default=Path("/tmp"), type=Path)
    parser.add_argument("--files", type=int, default=81920, choices=(8192, 81920))
    parser.add_argument("--suite", required=True,
                        choices=("performance", "profile", "idle", "quality", "churn", "cgroup"))
    parser.add_argument("--variant", default="phase724", choices=("phase723", "phase724"))
    parser.add_argument("--idle-mode", default="phase724", choices=("stock", "phase723", "phase724"))
    parser.add_argument("--performance-burst", default=5, type=int, choices=range(41),
                        metavar="0..40")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    binaries = binary_paths(args.binaries)
    sqlite_version = ctypes.CDLL("libsqlite3.so.0").sqlite3_libversion
    sqlite_version.restype = ctypes.c_char_p
    metadata = {
        "utc_started": datetime.now(timezone.utc).isoformat(), "phase6_revision": bench.REVISION,
        "system": platform.uname()._asdict(), "cpu_count": os.cpu_count(),
        "python": platform.python_version(), "sqlite_python": sqlite3.sqlite_version,
        "sqlite_rust": sqlite_version().decode(),
        "git": command_output(["git", "--version"]), "suite": args.suite,
        "files": args.files, "variant": args.variant, "scratch": str(args.scratch),
        "performance_burst": args.performance_burst, "idle_mode": args.idle_mode,
        "binaries_sha256": {k: bench.digest(path) for k, path in binaries.items()},
        "prototype_sha256": (args.binaries / "prototype.sha256").read_text().strip(),
        "sqlite": {"page_cache_kib": 4096, "mmap_bytes": 0, "journal": "DELETE", "sync": "FULL"},
        "measurement": {"process_address_space_mib": 3072, "tokio_workers": 2,
                        "journal_interval_s": 0.02, "warm_cold": "per-file DONTNEED, verify mincore"},
    }
    variant = args.idle_mode if args.suite == "idle" else args.variant
    publish(args.output / f"run-{args.suite}-{args.files}-{variant}.json", metadata)
    with tempfile.TemporaryDirectory(prefix="bm25-724-", dir=args.scratch) as scratch:
        with patch.object(bench, "db_path", db_path), patch.object(verify, "db_path", db_path):
            suites(args, Path(scratch), binaries)


if __name__ == "__main__":
    main()
