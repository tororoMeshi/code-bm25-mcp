#!/usr/bin/env python3
"""Compare Phase 3 MCP executables with the Phase 1 fixtures and Linux metrics."""
import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.dont_write_bytecode = True
from build import HERE, MODES, SERVER

sys.path.insert(0, str(HERE.parent / "eval-phase2"))
from evaluate import first_difference
from run import (
    BASELINE_REVISION, IDLE_SECONDS, QUERY, SYNTHETIC_FILES, TICKS, TOP_K, WORKERS,
    Server, ServerExit, make_fixture, write_csv,
)


def capture(server, mode, scenario, scope):
    row, results = server.measure_search(scope, reset_peak=True)
    if not 0 < len(results) <= TOP_K:
        raise ValueError(f"{scenario}: unexpected result count {len(results)}")
    if scope and any(r["path"] != scope and not r["path"].startswith(scope + "/")
                     for r in results):
        raise ValueError(f"{scenario}: result outside {scope}")
    log = server.cache / "code-bm25-mcp/usage.ndjson"
    usage = json.loads(log.read_text().splitlines()[-1])
    if (usage["results"], usage["top_k"]) != (len(results), TOP_K):
        raise ValueError(f"{scenario}: unexpected usage record")
    same_process = scenario in ("reuse_same_process", "path_reuse")
    reused = same_process or (mode == "baseline" and scenario == "reuse_restart")
    expected = "scanned" if mode == "streaming" else ("reused" if reused else "rebuilt")
    if usage["index"] != expected:
        raise ValueError(f"{scenario}: expected {expected}, got {usage['index']}")
    saved = [p.stat() for p in server.cache.rglob("*") if p.is_file() and p != log]
    return {
        **row,
        "index_state": usage["index"],
        "saved_files": len(saved),
        "saved_bytes": sum(file.st_size for file in saved),
        "saved_allocated_bytes": sum(file.st_blocks * 512 for file in saved),
        "usage_bytes": log.stat().st_size,
    }, results


def run_suite(binary, root, cache, fixture, mode, limit, timeout, reference, *, constrained):
    samples, failures = [], []
    changed = root / fixture["changed_file"]
    original = changed.read_bytes()
    first, separator, rest = original.partition(b"\n")
    # Modify a query term so that a stale index is also visible in the results.
    edited = first + b" // " + b"search " * 6 + separator + rest

    def search(scenarios):
        scenario = "initialize"
        started = time.perf_counter_ns()
        try:
            with Server(binary, root, cache, limit, timeout) as server:
                server.initialize()
                for scenario in scenarios:
                    if scenario == "changed":
                        changed.write_bytes(edited)
                    scope = fixture["path"] if scenario == "path_reuse" else None
                    started = time.perf_counter_ns()
                    row, results = capture(server, mode, scenario, scope)
                    samples.append({"scenario": scenario, **row})
                    expected = reference.setdefault(scenario, results)
                    difference = first_difference(expected, results)
                    if difference:
                        raise ValueError(f"{mode}/{scenario}: {difference}")
        except (ServerExit, TimeoutError) as error:
            failure = {
                "scenario": scenario, "exit_code": server.proc.returncode,
                "elapsed_ms_including_cleanup": round((time.perf_counter_ns() - started) / 1e6, 3),
                "lifetime_cpu_ms": round(1000 * (server.usage.ru_utime + server.usage.ru_stime), 3),
                "peak_rss_kib": server.usage.ru_maxrss, "error": str(error),
                "stderr": server.stderr[:1000],
            }
            if not constrained:
                raise RuntimeError(f"{mode}: {failure}") from error
            failures.append(failure)
            return False
        if server.proc.returncode:
            raise RuntimeError(f"{mode}/{scenario}: server exit {server.proc.returncode}")
        return True

    try:
        if search(("cold", "reuse_same_process", "path_reuse")):
            search(("reuse_restart", "changed"))
    finally:
        if changed.read_bytes() != original:
            changed.write_bytes(original)
    return samples, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binaries", required=True, type=Path)
    parser.add_argument("--candidate", type=Path, help="additional production executable")
    parser.add_argument("--output", required=True, type=Path, help="new measurement directory")
    parser.add_argument("--scratch", type=Path, help="parent directory for disposable inputs")
    parser.add_argument("--sizes", nargs="+", choices=["project", *SYNTHETIC_FILES],
                        default=["project", *SYNTHETIC_FILES])
    parser.add_argument("--repetitions", type=int, default=6)
    parser.add_argument("--limit-mib", type=int, default=3072)
    parser.add_argument("--constrained-mib", type=int, default=768,
                        help="address-space limit for an extra large run; 0 disables it")
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if (min(args.repetitions, args.timeout, args.limit_mib) <= 0
            or not 0 <= args.constrained_mib <= args.limit_mib):
        parser.error("require positive repetitions, timeout and main limit; constrained <= main limit")
    if args.output.exists() or len(set(args.sizes)) != len(args.sizes):
        parser.error("--output must be new and each size must be unique")
    binaries = {name: (args.binaries / name / SERVER).resolve(strict=True) for name in MODES}
    if args.candidate:
        binaries["production"] = args.candidate.resolve(strict=True)
    modes = tuple(binaries)
    rows, limited_rows, fixtures, failures = [], [], {}, {}
    with tempfile.TemporaryDirectory(prefix="bm25-phase3-", dir=args.scratch) as temporary:
        work = Path(temporary)
        filesystem = subprocess.check_output(
            ["findmnt", "-n", "-o", "FSTYPE", "-T", work], text=True).strip()

        for size in args.sizes:
            root, fixtures[size] = make_fixture(work, size)
            expected = {}
            for repeat in range(args.repetitions):
                offset = repeat % len(modes)
                order = modes[offset:] + modes[:offset]
                for mode in order:
                    print(f"{size} {mode} {repeat + 1}/{args.repetitions}", flush=True)
                    with tempfile.TemporaryDirectory(dir=work, prefix="cache-") as cache:
                        samples, _ = run_suite(
                            binaries[mode], root, Path(cache), fixtures[size], mode,
                            args.limit_mib, args.timeout, expected, constrained=False)
                    rows.extend({"size": size, "mode": mode, "repeat": repeat + 1, **sample}
                                for sample in samples)
            if size == "large" and args.constrained_mib:
                for mode in modes:
                    print(f"{size} {mode} constrained ({args.constrained_mib} MiB)", flush=True)
                    with tempfile.TemporaryDirectory(dir=work, prefix="cache-limit-") as cache:
                        samples, failures[mode] = run_suite(
                            binaries[mode], root, Path(cache), fixtures[size], mode,
                            args.constrained_mib, args.timeout, expected, constrained=True)
                    limited_rows.extend({"size": size, "mode": mode, "repeat": 1, **sample}
                                        for sample in samples)

    cpu = next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
               if line.startswith("model name"))
    metadata = {
        "baseline_revision": BASELINE_REVISION,
        "binary_sha256": {mode: hashlib.sha256(path.read_bytes()).hexdigest()
                          for mode, path in binaries.items()},
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": platform.platform(), "python": platform.python_version(),
        "cpu": cpu, "visible_cpus": len(os.sched_getaffinity(0)), "filesystem": filesystem,
        "tools": {cmd: subprocess.check_output([cmd, "--version"], text=True).strip()
                  for cmd in ("git", "rustc", "cargo")},
        "clock_ticks_per_second": TICKS, "tokio_workers": WORKERS, "idle_seconds": IDLE_SECONDS,
        "repetitions": args.repetitions, "limit_mib": args.limit_mib,
        "constrained_mib": args.constrained_mib, "timeout_seconds": args.timeout,
        "query": QUERY, "top_k": TOP_K, "fixtures": fixtures,
        "peak_scope": "request (VmHWM reset through /proc/<pid>/clear_refs before each request)",
        "cross_mode_result_comparison": "Phase 2 tolerance, same scenario across modes and repetitions",
        "constrained_failures": failures,
    }
    args.output.mkdir(parents=True)
    write_csv(args.output / "requests.csv", rows)
    write_csv(args.output / "constrained.csv", limited_rows)
    (args.output / "run.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"{len(rows)} requests, {len(limited_rows)} constrained requests: {args.output}")


if __name__ == "__main__":
    main()
