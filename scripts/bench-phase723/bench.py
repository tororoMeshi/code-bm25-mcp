#!/usr/bin/env python3
"""Phase 7.2.3 comparison on frozen Phase 6 inputs and local scratch directories."""

import argparse
import importlib.util
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from build import HERE, REPO, REVISION, build, digest

sys.path.insert(0, str(HERE.parent / "eval-phase2"))
import evaluate
from run import Server, RUNTIME_ENV, git

sys.path.insert(0, str(HERE.parent / "bench-phase72"))
spec = importlib.util.spec_from_file_location("phase722", HERE.parent / "bench-phase72/run.py")
phase722 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase722)
from memory import BENCH_QUERY, LIMIT, MARKERS, make_fixture

MODES = ("stock", "memory", "disk")
TIMEOUT = 180


@contextmanager
def settings(mode, **extra):
    env = {key: value for key, value in RUNTIME_ENV.items()
           if not key.startswith(("BM25_", "MALLOC_")) and key not in ("GLIBC_TUNABLES", "LD_PRELOAD")}
    env.update(BM25_DIFF_MODE=mode, **{key: str(value) for key, value in extra.items()})
    with patch.dict(RUNTIME_ENV, env, clear=True):
        yield env


@contextmanager
def start(binary, root, cache, mode, **extra):
    server = Server(binary, root, cache, LIMIT, TIMEOUT)
    with settings(mode, **extra):
        server.__enter__()
    try:
        server.initialize()
        yield server
    finally:
        server.__exit__()


def db_path(cache):
    return next(cache.glob("code-bm25-mcp/phase723-sqlite-v1/*/active/index.sqlite"), None)


def database_stats(cache):
    db = db_path(cache)
    if db is None:
        return None
    st = db.stat()
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as connection:
        return {
            "bytes": st.st_size,
            "allocated_bytes": st.st_blocks * 512,
            "page_count": connection.execute("PRAGMA page_count").fetchone()[0],
            "free_pages": connection.execute("PRAGMA freelist_count").fetchone()[0],
            "page_bytes": connection.execute("PRAGMA page_size").fetchone()[0],
            "resident": phase722.resident_pages([db]),
        }


class JournalPeak:
    """Sample rollback-journal size every 20 ms. Shorter-lived peaks can be missed."""

    def __init__(self, cache, mode):
        self.cache = cache
        self.mode = mode
        self.maximum = 0
        self.stop = threading.Event()

    def __enter__(self):
        if self.mode == "disk":
            self.thread = threading.Thread(target=self.sample)
            self.thread.start()
        return self

    def sample(self):
        db = db_path(self.cache)
        while not self.stop.is_set():
            db = db or db_path(self.cache)
            if db:
                journal = db.with_name(db.name + "-journal")
                try:
                    self.maximum = max(self.maximum, journal.stat().st_size)
                except FileNotFoundError:
                    pass
            self.stop.wait(0.02)

    def __exit__(self, *_):
        self.stop.set()
        if self.mode == "disk":
            self.thread.join()


def request(server, mode, kind, reference, label, trace, marker=None, changed=None,
            query=BENCH_QUERY, expected_changes=None):
    with JournalPeak(server.cache, mode) as journal:
        row, hits = server.measure_search(None, query=query, reset_peak=True)
    if marker and not any(hit["path"] == changed and hit["line"] == 1
                          and marker.decode() in hit["snippet"] for hit in hits):
        raise ValueError(f"{mode}/{kind}: required fresh marker {marker!r} missing")
    phase722.check_equal(reference, label, row["result_sha256"])
    usage = json.loads((server.cache / "code-bm25-mcp/usage.ndjson").read_text().splitlines()[-1])
    record = {
        **row, "kind": kind, "case": label, "index_state": usage["index"],
        "search_duration_ms": usage["duration_ms"],
        "smaps_kib": phase722.proc_memory(server.proc.pid),
        "journal_sample_peak_bytes": journal.maximum if mode == "disk" else None,
    }
    if mode != "stock":
        stage = json.loads(trace.read_text().splitlines()[-1])
        if expected_changes is not None and stage["retokenized"] != expected_changes:
            raise ValueError(f"{mode}/{kind}: expected {expected_changes} tokenized files, got {stage}")
        record["stages"] = stage
    return record


def fixture_data(work, size):
    root, fixture = make_fixture(work, "large", file_count=size)
    if size in (8192, 81920):
        prior = REPO / f"docs/benchmarks/phase7.2.2-data/phase6-{size}.json"
        expected = json.loads(prior.read_text())["fixture"]
        for key in ("source_bytes", "files", "fixture_sha256", "changed_file"):
            if fixture[key] != expected[key]:
                raise ValueError(f"fixture mismatch with Phase 7.2.2: {size}/{key}")
    paths = phase722.fixture_paths(root)
    path = root / fixture["changed_file"]
    original, stamp = path.read_bytes(), path.stat()

    def set_source(data):
        path.write_bytes(data)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        actual = path.stat()
        if actual.st_size != stamp.st_size or actual.st_mtime_ns != stamp.st_mtime_ns:
            raise ValueError("input size or mtime changed")

    def edit(marker):
        set_source(original.replace(b"search", marker, 1))

    return root, fixture, paths, path, original, set_source, edit


def phase6_suite(work, output, binaries, size, repetitions, burst):
    root, fixture, paths, _, _, _, edit = fixture_data(work, size)
    caches = work / "caches"
    caches.mkdir()
    references = {}
    runs = []
    for rep in range(repetitions):
        order = MODES if rep % 2 == 0 else tuple(reversed(MODES))
        for mode in order:
            cache = caches / f"rep{rep + 1}-{mode}"
            cache.mkdir()
            trace = cache / "trace.ndjson"
            before = phase722.cache_sample(root, paths)
            rows = []
            with start(binaries[mode], root, cache, mode, BM25_DIFF_TRACE=trace) as server:
                ready = phase722.proc_memory(server.proc.pid)
                cases = [("initial", 0), *(("reuse", 0) for _ in range(4)),
                         ("edit", 1), ("reuse", 1)]
                if rep == 0:
                    cases.extend(("burst", i + 2) for i in range(burst))
                cases.extend(("reuse", cases[-1][1]) for _ in range(4))
                for kind, cycle in cases:
                    marker = MARKERS[cycle % len(MARKERS)]
                    if kind != "reuse":
                        edit(marker)
                    changes = size if kind == "initial" else int(kind != "reuse")
                    row = request(server, mode, kind, references, marker.decode(), trace,
                                  marker, fixture["changed_file"], expected_changes=changes)
                    if kind in ("initial", "edit") or len(rows) == len(cases) - 1:
                        row["disk"] = database_stats(cache)
                    rows.append({"cycle": cycle, **row})
            if server.proc.returncode:
                raise ValueError(f"{mode}: exited {server.proc.returncode}")
            after = phase722.cache_sample(root, paths)
            runs.append({"mode": mode, "repetition": rep + 1, "requests": rows,
                         "ready_smaps_kib": ready, "exit_peak_rss_kib": server.usage.ru_maxrss,
                         "page_cache_before": before, "page_cache_after": after,
                         "disk": database_stats(cache), "stderr": server.stderr})
            print(f"{size}/{rep + 1}/{mode}: {len(rows)} requests", flush=True)
    phase722.write_json(output / f"phase6-{size}.json", {
        "fixture": fixture, "query": BENCH_QUERY, "runs": runs,
    })


def idle_suite(work, output, binaries, size, seconds):
    root, fixture, paths, _, _, _, edit = fixture_data(work, size)
    refs = {}
    runs = {}
    # Initialize the three modes serially. Idle intervals can overlap.
    from contextlib import ExitStack
    with ExitStack() as stack:
        servers = {}
        deadlines = {}
        for mode in MODES:
            cache = work / mode
            cache.mkdir()
            trace = cache / "trace.ndjson"
            edit(MARKERS[0])
            binary = binaries[mode] if mode != "stock" else binaries["delta"]
            server = stack.enter_context(start(binary, root, cache, mode, BM25_DIFF_TRACE=trace,
                                               BM25_DIFF_RELEASE_AFTER=2))
            servers[mode] = (server, trace)
            row = request(server, mode, "initial", refs, "fixed", trace, expected_changes=size)
            deadlines[mode] = time.monotonic() + seconds
            runs[mode] = {"initial": row, "initial_input_cache": phase722.cache_sample(root, paths),
                          "initial_disk": database_stats(cache)}
            print(f"idle/{mode}: initial complete", flush=True)
        for mode, (server, trace) in servers.items():
            time.sleep(max(0, deadlines[mode] - time.monotonic()))
            cache = server.cache
            run = runs[mode]
            run["idle_seconds"] = round(seconds + time.monotonic() - deadlines[mode], 3)
            run["idle_smaps_kib"] = phase722.proc_memory(server.proc.pid)
            run["idle_input_cache"] = phase722.cache_sample(root, paths)
            run["idle_disk"] = database_stats(cache)
            run["resume_and_release"] = request(server, mode, "resume_and_release", refs, "fixed",
                                                trace, expected_changes=0)
            run["released_smaps_kib"] = phase722.proc_memory(server.proc.pid)
            run["after_release"] = request(server, mode, "after_release", refs, "fixed", trace,
                                           expected_changes=0 if mode == "disk" else size)
            print(f"idle/{mode}: measured wait, release and resume", flush=True)
    for mode, (server, trace) in servers.items():
        with start(binaries[mode], root, server.cache, mode, BM25_DIFF_TRACE=trace) as restarted:
            runs[mode]["after_restart"] = request(restarted, mode, "after_restart", refs, "fixed",
                                                  trace, expected_changes=0 if mode == "disk" else size)
        if server.proc.returncode or restarted.proc.returncode:
            raise ValueError(f"{mode} idle or restart server exited unexpectedly")
    phase722.write_json(output / "idle.json", {"fixture": fixture, "runs": runs})


def churn_suite(work, output, binaries, cycles):
    # Same active vocabulary size with new words every cycle. Use enough terms
    # to exercise dictionary reclamation and SQLite free pages observably.
    root = work / "tree"
    root.mkdir()
    git("init", "-q", "--template=", cwd=root)
    source = root / "turnover.rs"
    refs = {}
    runs = {}
    for mode in MODES:
        cache = work / mode
        cache.mkdir()
        trace = cache / "trace.ndjson"
        rows = []
        with start(binaries[mode], root, cache, mode, BM25_DIFF_TRACE=trace) as server:
            for i in range(cycles + 1):
                term = f"lexicon{i:04}"
                source.write_text("".join(
                    f"common {term} row{j:05} {term}word{j:05}\n" for j in range(2048)))
                row = request(server, mode, "turnover", refs, i, trace, query=f"common {term}",
                              expected_changes=1)
                if mode == "disk":
                    row["disk"] = database_stats(cache)
                rows.append(row)
        runs[mode] = rows
        print(f"churn/{mode}: {cycles} replacements", flush=True)
    db = db_path(work / "disk")
    with sqlite3.connect(db) as connection:
        dictionary = connection.execute("SELECT count(*),max(id),sum(df) FROM terms").fetchone()
    phase722.write_json(output / "churn.json", {
        "cycles": cycles, "runs": runs, "disk_dictionary_final_count_maxid_sumdf": dictionary,
    })


def metadata(output, binaries, args):
    group = Path("/proc/self/cgroup").read_text().strip()
    cgroup_path = Path("/sys/fs/cgroup") / group.split("::", 1)[1].strip("/")
    phase722.write_json(output / "run.json", {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "revision": REVISION, "platform": platform.platform(), "libc": platform.libc_ver(),
        "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "rust": subprocess.check_output(["rustc", "-Vv"], text=True).strip(),
        "git": subprocess.check_output(["git", "--version"], text=True).strip(),
        "scratch_filesystem": subprocess.check_output(
            ["stat", "-f", "-c", "%T", args.scratch], text=True).strip(),
        "limits": {"address_space_mib": LIMIT, "timeout_seconds": TIMEOUT,
                   "dedicated_cgroup": False, "proc_cgroup": group,
                   "cgroup_writeable": os.access(cgroup_path, os.W_OK),
                   "memory_max": (cgroup_path / "memory.max").read_text().strip(),
                   "tokio_workers": RUNTIME_ENV["TOKIO_WORKER_THREADS"]},
        "cpu_model": next(line.split(": ", 1)[1] for line in
                          Path("/proc/cpuinfo").read_text().splitlines()
                          if line.startswith("model name")),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "scripts_sha256": {p.name: digest(p) for p in sorted(HERE.iterdir()) if p.is_file()},
        "binaries_sha256": {mode: digest(binary) for mode, binary in binaries.items()},
        "parameters": {key: str(value) if isinstance(value, Path) else value
                       for key, value in vars(args).items()},
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--target", type=Path, default=REPO / "target/phase723")
    parser.add_argument("--binaries", type=Path, help="prepared directory with stock, delta, probe")
    parser.add_argument("--suite", choices=("performance", "idle", "quality", "churn"),
                        nargs="+", default=["quality", "performance", "idle", "churn"])
    parser.add_argument("--files", type=int, choices=(128, 8192, 81920), nargs="+",
                        default=[8192, 81920])
    parser.add_argument("--idle-seconds", type=float, default=300)
    parser.add_argument("--repetitions", type=int, default=2)
    parser.add_argument("--small-burst", type=int, default=40)
    parser.add_argument("--large-burst", type=int, default=5)
    parser.add_argument("--churn", type=int, default=40)
    args = parser.parse_args()
    if not (args.repetitions > 0 and args.idle_seconds >= 0 and args.churn >= 1
            and min(args.small_burst, args.large_burst) >= 0):
        parser.error("invalid repetition, edit count or idle time")
    output = args.output.resolve()
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="bm25-phase723-", dir=args.scratch) as tmp:
        work = Path(tmp)
        if args.binaries:
            stock, delta, probe = (args.binaries.resolve() / name for name in ("stock", "delta", "probe"))
        else:
            stock, delta, probe = build(work, args.target.resolve())
        binaries = {"stock": stock, "memory": delta, "disk": delta, "delta": delta, "probe": probe}
        metadata(output, binaries, args)
        for suite in dict.fromkeys(args.suite):
            folder = work / suite
            folder.mkdir()
            if suite == "quality":
                from verify import verify
                verify(folder, output, binaries)
            if suite == "performance":
                for size in args.files:
                    fixture = folder / str(size)
                    fixture.mkdir()
                    phase6_suite(fixture, output, binaries, size, args.repetitions,
                                 args.large_burst if size == 81920 else args.small_burst)
            if suite == "idle":
                idle_suite(folder, output, binaries, max(args.files), args.idle_seconds)
            if suite == "churn":
                churn_suite(folder, output, binaries, args.churn)


if __name__ == "__main__":
    sys.modules["bench"] = sys.modules[__name__]
    main()
