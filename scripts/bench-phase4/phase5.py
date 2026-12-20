#!/usr/bin/env python3
"""Compare working-tree memory, index capacity, and latency with Phase 4.2 or 5."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile

from memory import (
    BENCH_QUERY, FILES, LIMIT, MARKERS, REPO, RESPONSE_TIMEOUT, RUNTIME_ENV,
    Server, build, digest, make_fixture, parse_trace,
)


def measure(binary, work, root, path, original, stamp, mode, limit, rebuilds, reuse):
    cache = work / mode
    requests = []
    RUNTIME_ENV.pop("BM25_PHASE41_FINAL_REQUEST", None)
    cases = [("cold" if cycle == 0 else "rebuild", cycle) for cycle in range(rebuilds + 1)]
    cases.extend(("reuse", rebuilds) for _ in range(reuse))
    with Server(binary, root, cache, limit, RESPONSE_TIMEOUT) as server:
        server.initialize()
        for kind, cycle in cases:
            marker = MARKERS[cycle % len(MARKERS)]
            if kind != "reuse":
                path.write_bytes(original.replace(b"search", marker, 1))
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            row, results = server.measure_search(None, query=BENCH_QUERY, reset_peak=True)
            if not any(hit["path"] == path.relative_to(root).as_posix() and hit["line"] == 1
                       and marker.decode() in hit["snippet"] for hit in results):
                raise ValueError(f"{mode}/{kind}: missing current marker")
            requests.append({"kind": kind, "cycle": cycle, **row})
        cache_files = list((cache / "code-bm25-mcp").iterdir())
        if {item.name for item in cache_files} != {"usage.ndjson"}:
            raise ValueError(f"{mode}: unexpected disk index files")
        states = [json.loads(line)["index"] for line in cache_files[0].read_text().splitlines()]
        if states != ["reused" if kind == "reuse" else "rebuilt" for kind, _ in cases]:
            raise ValueError(f"{mode}: unexpected index states: {states}")
    if server.proc.returncode != 0:
        raise ValueError(f"{mode} exited {server.proc.returncode}")
    builds = [stage for stage in parse_trace(server.stderr) if stage["stage"] == "built"]
    return {"requests": requests, "index_builds": builds, "limit_mib": limit,
            "exit_peak_rss_kib": server.usage.ru_maxrss, "binary_sha256": digest(binary)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--baseline-phase", choices=("4.2", "5"), default="4.2")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--files", type=int, nargs="+", choices=FILES, default=FILES)
    parser.add_argument("--rebuilds", default=2, type=int)
    parser.add_argument("--reuse", default=8, type=int)
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    args = parser.parse_args()
    if args.output.exists():
        parser.error("--output must be a new path")
    previous = json.loads((REPO / "docs/benchmarks/phase4.2-data/measurements.json").read_bytes())
    reference = previous["variants"]["sorted"]
    hashes = reference["source_sha256"]
    if args.baseline_phase == "5":
        phase5 = REPO / "docs/benchmarks/phase5-data/performance.json"
        hashes = json.loads(phase5.read_bytes())["source_sha256"]["candidate"]
    for name, sha in hashes.items():
        if digest(args.baseline / name) != sha:
            raise ValueError(f"Phase {args.baseline_phase} baseline hash mismatch: {name}")
    expected = {entry["fixture"]["files"]: entry["fixture"] for entry in reference["inputs"]}
    report = {"started_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
              "rust": subprocess.check_output(["rustc", "-Vv"], text=True),
              "cpu_affinity": sorted(os.sched_getaffinity(0)), "query": BENCH_QUERY,
              "tokio_workers": int(RUNTIME_ENV["TOKIO_WORKER_THREADS"]),
              "rebuilds": args.rebuilds, "reuse": args.reuse,
              "source_sha256": {}, "inputs": []}
    with tempfile.TemporaryDirectory(prefix="code-bm25-phase5-perf-", dir=args.scratch) as temp:
        work = Path(temp)
        binaries = {}
        for name, source in (("baseline", args.baseline), ("candidate", REPO)):
            directory = work / name
            directory.mkdir()
            stock, instrumented, hashes = build(
                directory, REPO / f"target/phase5/perf-{name}", source_root=source)
            binaries[name] = (stock, instrumented)
            report["source_sha256"][name] = hashes
        for size in args.files:
            case = work / str(size)
            case.mkdir()
            root, fixture = make_fixture(case, "large", file_count=size)
            if fixture != expected[size]:
                raise ValueError(f"{size}: fixture differs from Phase 4.2")
            path = root / fixture["changed_file"]
            original, stamp = path.read_bytes(), path.stat()
            results = {"fixture": fixture, "trials": {}}
            # Reverse the second stock pair to balance filesystem cache and order effects.
            trials = [(name, kind, limit, round_no)
                      for kind, limit, round_no, order in (
                          ("stock", LIMIT, 1, ("baseline", "candidate")),
                          ("stock", LIMIT, 2, ("candidate", "baseline")),
                          ("instrumented", LIMIT, 1, ("baseline", "candidate")),
                      ) for name in order]
            if size == FILES[0]:
                trials.extend((name, "stock", 768, 1) for name in binaries)
            for name, kind, limit, round_no in trials:
                tag = f"{name}-{kind}-{limit}-{round_no}"
                print(f"{size:,} files: {tag}", flush=True)
                binary = binaries[name][kind == "instrumented"]
                results["trials"][tag] = measure(
                    binary, case, root, path, original, stamp, tag, limit, args.rebuilds,
                    args.reuse if kind == "stock" else 1)
            report["inputs"].append(results)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    print(args.output)


if __name__ == "__main__":
    main()
