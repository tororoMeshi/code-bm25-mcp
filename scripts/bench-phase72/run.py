#!/usr/bin/env python3
"""Reproduce Phase 7.2.2 from the fixed Phase 6 revision on Linux/glibc."""

import argparse
import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
from instrument import HERE, instrument

REPO = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "bench-phase4"))
from memory import BENCH_QUERY, LIMIT, MARKERS, RUNTIME_ENV, Server, digest, make_fixture
from run import export_revision, git

REVISION = "ba820706e9efaff0bc6c804874ca7a099989525f"
MODES = ("stock", "time", "heap")
VARIANTS = ("spread", "large-file", "long-line", "dense")
TIMEOUT = 180


def compile_variants(work, target):
    source = work / "source"
    export_revision(REVISION, source)
    files = ("Cargo.toml", "Cargo.lock", "src/main.rs", "src/search.rs", "src/search/compact.rs")
    source_hashes = {name: digest(source / name) for name in files}
    existing = json.loads((REPO / "docs/benchmarks/phase6-data/performance.json").read_text())
    for name, expected in existing["source_sha256"]["candidate"].items():
        if source_hashes[name] != expected:
            raise ValueError(f"Phase 6 source hash mismatch: {name}")
    shutil.copytree(source, work / "source-before")
    binaries = {}
    for mode in MODES:
        if mode == "time":
            instrument(source)
        env = os.environ.copy()
        env.pop("BM25_PHASE72_HEAP", None)
        if mode == "heap":
            env["BM25_PHASE72_HEAP"] = "1"
        cmd = ["cargo", "build", "--release", "--locked", "-j", "2",
               "--target-dir", target, "--bin", "code-bm25-mcp"]
        subprocess.run(cmd, cwd=source, env=env, check=True)
        binaries[mode] = work / mode
        shutil.copy2(target / "release/code-bm25-mcp", binaries[mode])
    return binaries, source_hashes


def proc_memory(pid):
    raw = Path(f"/proc/{pid}/smaps_rollup").read_text()
    keys = {"Rss", "Pss", "Pss_Anon", "Pss_File", "Pss_Shmem", "Anonymous", "Private_Dirty", "Swap"}
    values = {}
    for line in raw.splitlines():
        name, _, rest = line.partition(":")
        if name in keys:
            values[name] = int(rest.split()[0])
    return values


def resident_pages(paths):
    """mincore on input files only, without reading/touching their pages."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_long)
    libc.mmap.restype = ctypes.c_void_p
    libc.mincore.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_ubyte))
    libc.munmap.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
    page_size = os.sysconf("SC_PAGE_SIZE")
    pages = present = 0
    for path in paths:
        with path.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            if not size:
                continue
            size_pages = (size + page_size - 1) // page_size
            vector = (ctypes.c_ubyte * size_pages)()
            address = libc.mmap(None, size, 0, 1, file.fileno(), 0)  # PROT_NONE, MAP_SHARED
            if address == ctypes.c_void_p(-1).value:
                raise OSError(ctypes.get_errno(), "mmap")
            try:
                if libc.mincore(address, size, vector):
                    raise OSError(ctypes.get_errno(), "mincore")
                present += sum(byte & 1 for byte in vector)
                pages += size_pages
            finally:
                libc.munmap(address, size)
    return {"files": len(paths), "resident_pages": present, "pages": pages, "page_size": page_size}


def cache_sample(root, paths):
    step = max(1, (len(paths) + 511) // 512)
    return resident_pages([root / item for item in paths[::step]])


def make_shape(work, variant):
    # 2^18 records, exactly 64 bytes including the delimiter. Only the
    # designated factor changes relative to its stated control.
    root = work / variant
    root.mkdir()
    spread = variant in ("spread", "dense")
    count = 32 if spread else 1
    files = []
    fingerprint = hashlib.sha256()
    delimiter = b" " if variant == "long-line" else b"\n"
    records = 262_144 // count
    for i in range(count):
        path = Path(f"module-{i:02}.txt")
        files.append(path)
        rows = bytearray()
        for n in range(i * records, (i + 1) * records):
            term = f"lex{n:06d}" if variant == "dense" else "lex000000"
            row = f"search index {term} alpha beta gamma delta work parse source".encode()
            rows.extend(row.ljust(63) + delimiter)
        if len(rows) != records * 64:
            raise ValueError("shape record width changed")
        (root / path).write_bytes(rows)
        fingerprint.update(os.fsencode(path) + b"\0" + hashlib.sha256(rows).digest())
    git("init", "-q", "--template=", cwd=root)
    git("-c", "core.autocrlf=false", "add", "-f", "--", ".", cwd=root)
    info = {
        "files": count, "source_bytes": 262_144 * 64, "fixture_sha256": fingerprint.hexdigest(),
        "max_file_bytes": records * 64, "max_line_bytes": records * 64 if variant == "long-line" else 63,
        "changed_file": files[0].as_posix(),
    }
    return root, info, files


def parse_trace(stderr):
    groups = []
    row = {"stages": {}, "heap": {}, "index": {}, "resident_kib": {}}
    post = {}
    for line in stderr.splitlines():
        fields = line.split()
        if not fields:
            continue
        key, *parts = fields
        if key == "phase72-stage":
            name, *values = parts
            columns = ("calls", "ns", "peak_live_bytes", "peak_growth_bytes",
                       "peak_above_endpoints_bytes", "allocation_growth_bytes", "allocation_free_bytes")
            row["stages"][name] = dict(zip(columns, map(int, values), strict=True))
        elif key == "phase72-heap":
            name, *values = parts
            columns = ("live_bytes", "arena_bytes", "arena_used_bytes", "arena_free_bytes", "mmap_bytes")
            destination = row if name in ("built", "request_end") else post
            destination.setdefault("heap", {})[name] = dict(zip(columns, map(int, values), strict=True))
        elif key == "phase41-index":
            name, used, capacity = parts
            row["index"][name] = {"used_bytes": int(used), "capacity_bytes": int(capacity)}
        elif key == "phase41-shape":
            names = ("sources", "documents", "body_pairs", "terms", "unused1", "unused2",
                     "document_struct_bytes", "index_struct_bytes")
            row["shape"] = dict(zip(names, map(int, parts), strict=True))
        elif key == "phase41-token-occurrences":
            row["token_occurrences"] = int(parts[0])
        elif key == "phase72-resident":
            label, name, number = parts
            post.setdefault("resident_kib", {}).setdefault(label, {})[name.rstrip(":")] = int(number)
        elif key == "phase72-trim":
            post["malloc_trim_result"] = int(parts[0])
        elif key == "phase72-end":
            groups.append(row)
            row = {"stages": {}, "heap": {}, "index": {}, "resident_kib": {}}
    return groups, post


def check_equal(reference, label, actual):
    expected = reference.setdefault(label, actual)
    if expected != actual:
        raise ValueError(f"response mismatch for {label}: {actual} != {expected}")


def request(server, kind, marker=None, changed=None, *, query=BENCH_QUERY):
    row, hits = server.measure_search(None, query=query, reset_peak=True)
    log = server.cache / "code-bm25-mcp/usage.ndjson"
    usage = json.loads(log.read_text().splitlines()[-1])
    state = "reused" if kind in ("reuse", "resume") else "rebuilt"
    if kind == "post_trim":
        state = "rebuilt"
    if usage["index"] != state or not hits:
        raise ValueError(f"{kind}: expected {state} with hits, got {usage}")
    if marker is not None and not any(hit["path"] == changed and hit["line"] == 1
                                     and marker.decode() in hit["snippet"] for hit in hits):
        raise ValueError(f"{kind}: same-size, same-mtime edit missing: {marker}")
    return {"kind": kind, "index_state": state, "search_duration_ms": usage["duration_ms"],
            "smaps_kib": proc_memory(server.proc.pid), **row}


def write_json(path, value):
    with path.open("x") as output:
        json.dump(value, output, indent=2, ensure_ascii=False, allow_nan=False)
        output.write("\n")


def finish_server(output, name, mode, server, rows):
    if server.proc.returncode:
        raise ValueError(f"{name}/{mode}: exit {server.proc.returncode}")
    stages, diagnostic = parse_trace(server.stderr)
    if len(stages) != (0 if mode == "stock" else len(rows)):
        raise ValueError(f"{name}/{mode}: missing or unexpected trace records")
    if stages:
        for row, trace in zip(rows, stages, strict=True):
            row["trace"] = trace
        (output / f"{name}-{mode}.stderr").write_text(server.stderr)
    return {"mode": mode, "requests": rows, "diagnostic": diagnostic,
            "exit_peak_rss_kib": server.usage.ru_maxrss}


def fixture_paths(root):
    return [Path(os.fsdecode(p)) for p in git("ls-files", "-z", cwd=root).split(b"\0") if p]


def phase6_suite(work, output, binaries, size, burst, repetitions):
    name = f"phase6-{size}"
    root, fixture = make_fixture(work, "large", file_count=size)
    paths = fixture_paths(root)
    fixture["max_file_bytes"] = (root / "group-01/module-00001.rs").stat().st_size
    fixture["max_line_bytes"] = max(len(line) for line in
                                   (root / "group-01/module-00001.rs").read_bytes().splitlines())
    edit_path = root / fixture["changed_file"]
    original, stamp = edit_path.read_bytes(), edit_path.stat()
    reference = {}
    runs = []
    for rep in range(repetitions):
        for mode in MODES if rep % 2 == 0 else reversed(MODES):
            label = f"{name}-rep{rep + 1}"
            before = cache_sample(root, paths)
            rows = []
            with Server(binaries[mode], root, work / f"{label}-{mode}", LIMIT, TIMEOUT) as server:
                server.initialize()
                ready = proc_memory(server.proc.pid)
                cases = [("initial", 0), *(("reuse", 0) for _ in range(4)),
                         ("edit", 1), ("reuse", 1)]
                if rep == 0:
                    cases.extend(("burst", i + 2) for i in range(burst))
                cases.extend(("reuse", cases[-1][1]) for _ in range(4))
                for kind, cycle in cases:
                    marker = MARKERS[cycle % len(MARKERS)]
                    if kind != "reuse":
                        edit_path.write_bytes(original.replace(b"search", marker, 1))
                        os.utime(edit_path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    row = request(server, kind, marker, fixture["changed_file"])
                    check_equal(reference, marker, row["result_sha256"])
                    rows.append({"cycle": cycle, **row})
            after = cache_sample(root, paths)
            run = finish_server(output, label, mode, server, rows)
            runs.append({"repetition": rep + 1, "smaps_ready_kib": ready,
                         "page_cache_before": before, "page_cache_after": after, **run})
            print(f"{label}/{mode}: {len(rows)} requests", flush=True)
    write_json(output / f"{name}.json", {"fixture": fixture, "runs": runs, "query": BENCH_QUERY})
    shutil.rmtree(root)


def idle_suite(work, output, binaries, size, seconds):
    root, fixture = make_fixture(work, "large", file_count=size)
    paths = fixture_paths(root)
    live, saved = {}, {}
    reference = {}
    with ExitStack() as stack:
        for mode in ("stock", "heap"):
            env = {"BM25_PHASE72_RELEASE_REQUEST": "2"} if mode == "heap" else {}
            with patch.dict(RUNTIME_ENV, env):
                server = stack.enter_context(Server(binaries[mode], root, work / f"idle-{mode}", LIMIT, TIMEOUT))
            server.initialize()
            ready = proc_memory(server.proc.pid)
            first = request(server, "initial")
            check_equal(reference, "initial", first["result_sha256"])
            live[mode] = (server, ready, time.monotonic(), [first])
        before = cache_sample(root, paths)
        print(f"idle: waiting {seconds}s", flush=True)
        for mode, (server, _, started, _) in live.items():
            time.sleep(max(0, started + seconds - time.monotonic()))
            saved[mode] = {"elapsed_s": time.monotonic() - started, **proc_memory(server.proc.pid)}
        after = cache_sample(root, paths)
        for mode, (server, _, _, rows) in live.items():
            rows.append(request(server, "resume"))
            check_equal(reference, "initial", rows[-1]["result_sha256"])
            if mode == "heap":
                rows.append(request(server, "post_trim"))
                check_equal(reference, "initial", rows[-1]["result_sha256"])
    runs = [{**finish_server(output, "idle", mode, server, rows),
             "smaps_ready_kib": ready, "idle_smaps_kib": saved[mode]}
            for mode, (server, ready, _, rows) in live.items()]
    write_json(output / "idle.json", {"fixture": fixture, "runs": runs, "query": BENCH_QUERY,
                                    "page_cache_before": before, "page_cache_after": after})
    shutil.rmtree(root)


def shape_suite(work, output, binaries, repetitions):
    for variant in VARIANTS:
        root, fixture, paths = make_shape(work, variant)
        runs, reference = [], {}
        for rep in range(repetitions):
            for mode in MODES if rep % 2 == 0 else reversed(MODES):
                label = f"{variant}-rep{rep + 1}"
                before = cache_sample(root, paths)
                with Server(binaries[mode], root, work / f"{label}-{mode}", LIMIT, TIMEOUT) as server:
                    server.initialize()
                    rows = [request(server, kind, query="search index") for kind in ("initial", "reuse", "reuse")]
                    for row in rows:
                        check_equal(reference, "search index", row["result_sha256"])
                after = cache_sample(root, paths)
                runs.append({"repetition": rep + 1, "page_cache_before": before, "page_cache_after": after,
                             **finish_server(output, label, mode, server, rows)})
        # Optional eviction is scoped to this synthetic input. Actual cache state is measured.
        pre_evict = cache_sample(root, paths)
        for path in paths:
            with (root / path).open("rb") as file:
                os.fsync(file.fileno())
                os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        evicted = cache_sample(root, paths)
        with Server(binaries["stock"], root, work / f"{variant}-eviction", LIMIT, TIMEOUT) as server:
            server.initialize()
            row = request(server, "initial", query="search index")
            check_equal(reference, "search index", row["result_sha256"])
        eviction = {**finish_server(output, f"{variant}-eviction", "stock", server, [row]),
                    "pre_eviction": pre_evict, "before": evicted, "after": cache_sample(root, paths)}
        write_json(output / f"{variant}.json", {"fixture": fixture, "runs": runs, "query": "search index",
                                               "page_cache_eviction": eviction})
        print(f"shape/{variant}: {len(runs)} processes and one cache eviction attempt", flush=True)
        shutil.rmtree(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new output directory")
    parser.add_argument("--target", type=Path, default=REPO / "target/phase72")
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--sizes", type=int, nargs="*", choices=(8192, 81920), default=[8192, 81920])
    parser.add_argument("--idle-size", type=int, choices=(8192, 81920), default=81920)
    parser.add_argument("--idle-seconds", type=int, default=300, help="0 skips idle experiment")
    parser.add_argument("--burst", type=int, default=40, help="continuous edits for 8,192 files")
    parser.add_argument("--large-burst", type=int, default=5, help="continuous edits for 81,920 files")
    parser.add_argument("--repetitions", type=int, default=2)
    parser.add_argument("--skip-shapes", action="store_true")
    parser.add_argument("--quality", action="store_true")
    args = parser.parse_args()
    if args.repetitions < 1 or min(args.idle_seconds, args.burst, args.large_burst) < 0:
        parser.error("invalid repetition, burst or idle duration")
    output = args.output.resolve()
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="bm25-phase72-", dir=args.scratch) as tmp:
        work = Path(tmp)
        binaries, source_hashes = compile_variants(work, args.target.resolve())
        write_json(output / "run.json", {
            "revision": REVISION, "source_sha256": source_hashes,
            "binary_sha256": {mode: digest(binary) for mode, binary in binaries.items()},
            "started_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
            "libc": platform.libc_ver(), "cores": len(os.sched_getaffinity(0)),
            "rustc": subprocess.check_output(["rustc", "-V"], text=True).strip(),
            "git": subprocess.check_output(["git", "--version"], text=True).strip(),
            "target": str(args.target.resolve()), "scratch": str(args.scratch.resolve()),
            "cgroup": Path("/proc/self/cgroup").read_text().strip(),
            "limit_as_mib": LIMIT, "tokio_workers": int(RUNTIME_ENV["TOKIO_WORKER_THREADS"]),
            "timeout_s": TIMEOUT,
            "options": {k: v for k, v in vars(args).items() if not isinstance(v, Path)},
        })
        if args.quality:
            from quality import verify
            verify(work, output, binaries)
        for size in args.sizes:
            phase6_suite(work, output, binaries, size, args.burst if size == 8192 else args.large_burst,
                         args.repetitions)
        if not args.skip_shapes:
            shape_suite(work, output, binaries, args.repetitions)
        if args.idle_seconds:
            idle_suite(work, output, binaries, args.idle_size, args.idle_seconds)


if __name__ == "__main__":
    main()
