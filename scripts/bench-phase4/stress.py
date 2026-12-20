#!/usr/bin/env python3
"""Exercise the resident index on a disposable, resource-bounded Git fixture."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench-phase1"))
from run import (LINES_PER_FILE, QUERY, WORKERS, Server, ServerExit,
                 make_fixture, proc_metrics)

FILES = 81_920
LIMIT = 3072
REBUILD_LIMIT = 2048
TIGHT_LIMIT = 768
TIMEOUT = 90
CLIENTS = 2


def require(condition, message):
    if not condition:
        raise ValueError(message)


def state(cache):
    log = cache / "code-bm25-mcp/usage.ndjson"
    require(list(log.parent.iterdir()) == [log], "unexpected persisted index")
    return [json.loads(line)["index"] for line in log.read_text().splitlines()]


def memory(servers):
    rows = []
    for server in servers:
        metrics = proc_metrics(server.proc.pid)
        smaps = Path(f"/proc/{server.proc.pid}/smaps_rollup").read_text()
        pss = next(int(line.split()[1]) for line in smaps.splitlines() if line.startswith("Pss:"))
        rows.append({**{name: metrics[name] for name in ("VmRSS", "VmHWM", "VmSize")},
                     "Pss": pss})
    return {"processes_kib": rows,
            "total_rss_kib": sum(row["VmRSS"] for row in rows),
            "total_pss_kib": sum(row["Pss"] for row in rows),
            "sum_hwm_kib": sum(row["VmHWM"] for row in rows)}


def concurrent(servers, operation):
    with ThreadPoolExecutor(max_workers=len(servers)) as pool:
        pending = [pool.submit(operation, server) for server in servers]
        peak = 0
        while any(not job.done() for job in pending):
            rss = 0
            for server in servers:
                try:
                    rss += proc_metrics(server.proc.pid)["VmRSS"]
                except (OSError, KeyError):
                    pass  # The request future reports any failed server.
            peak = max(peak, rss)
            time.sleep(0.05)
        return [job.result() for job in pending], peak


def pipeline(server, scope, reference, scoped_reference):
    expected = {}
    started = time.monotonic()
    for path, results in ((None, reference), (scope, scoped_reference)) * 2:
        args = {"query": QUERY, "top_k": 8}
        if path:
            args["path"] = path
        expected[server.send_request("tools/call", {"name": "search_code", "arguments": args})] = results
    durations = []
    while expected:
        response = server.receive("tools/call")
        result = response.get("result", {})
        require("error" not in response and not result.get("isError"), "pipelined MCP error")
        actual = json.loads(result["content"][0]["text"])
        require(actual == expected.pop(response["id"]), "pipelined result mismatch")
        durations.append(round((time.monotonic() - started) * 1000, 3))
    return durations


def verify_mcp_failure_and_recovery(binary, work):
    root, fixture = make_fixture(work, "large", file_count=1)
    cache = work / "io-cache"
    changed = root / fixture["changed_file"]
    subtree = changed.parent
    saved = work / "saved-subtree"
    with Server(binary, root, cache, TIGHT_LIMIT, TIMEOUT) as server:
        server.initialize()
        _, expected = server.measure_search(None)
        subtree.rename(saved)
        subtree.symlink_to(subtree.name)
        request = server.send_request("tools/call", {
            "name": "search_code", "arguments": {"query": QUERY, "top_k": 8},
        })
        response = server.receive("tools/call")
        require(response["id"] == request and response["error"]["code"] == -32603
                and "result" not in response, "expected internal error for source read failure")
        subtree.unlink()
        saved.rename(subtree)
        _, recovered = server.measure_search(None)
        require(expected == recovered and state(cache) == ["rebuilt", "rebuilt"],
                "failed request must not publish or reuse a generation")

    unavailable_cache = work / "cache-file"
    unavailable_cache.touch()
    with Server(binary, root, unavailable_cache, TIGHT_LIMIT, TIMEOUT) as server:
        server.initialize()
        _, results = server.measure_search(None)
        require(results == expected, "unavailable usage log changed search result")
    return {"source_error_code": response["error"]["code"],
            "recovery_matches": True, "unavailable_cache_search_matches": True}


def limited_trial(binary, root, cache, reference, limit, changed=None):
    completed = []
    scenario = "cold"
    original = changed.read_bytes() if changed else None
    try:
        with Server(binary, root, cache, limit, TIMEOUT) as server:
            server.initialize()
            row, results = server.measure_search(None, reset_peak=True)
            require(results == reference, "resource limit changed results")
            completed.append({"scenario": scenario, **row})
            if changed:
                for marker in ("markaa", "markbb", "markcc"):
                    scenario = marker
                    changed.write_bytes(original.replace(b"search", marker.encode(), 1))
                    row, hits = server.measure_search(None, query=marker, reset_peak=True)
                    require(len(hits) == 1 and marker in hits[0]["snippet"],
                            "resource limit changed updated result")
                    completed.append({"scenario": scenario, **row})
    except (ServerExit, TimeoutError) as error:
        return {"success": False, "completed": completed, "failed_scenario": scenario,
                "error": str(error), "exit_code": server.proc.returncode,
                "lifetime_peak_rss_kib": server.usage.ru_maxrss, "stderr": server.stderr[:400]}
    finally:
        if changed:
            changed.write_bytes(original)
    return {"success": True, "completed": completed}


def run(binary, streaming, work, idle_seconds):
    failure_checks = verify_mcp_failure_and_recovery(binary, work / "faults")
    print(f"Generating {FILES:,} synthetic files", flush=True)
    root, fixture = make_fixture(work, "large", file_count=FILES)
    cache = work / "cache"
    scope = fixture["path"]
    changed = root / fixture["changed_file"]
    original = changed.read_bytes()
    stamp = changed.stat()

    with Server(streaming, root, work / "streaming", TIGHT_LIMIT, TIMEOUT) as stream:
        stream.initialize()
        oracle, reference = stream.measure_search(None, reset_peak=True)
        oracle_path, scoped_reference = stream.measure_search(scope, reset_peak=True)
        require(reference and scoped_reference, "empty streaming reference")
    print(f"Measuring {CLIENTS} production processes", flush=True)
    with ExitStack() as stack:
        servers = [stack.enter_context(Server(binary, root, cache, LIMIT, TIMEOUT))
                   for _ in range(CLIENTS)]
        for server in servers:
            server.initialize()
        ready = memory(servers)
        cold, cold_total_peak = concurrent(
            servers, lambda server: server.measure_search(None, reset_peak=True))
        require(all(results == reference for _, results in cold), "concurrent cold result mismatch")
        require(state(cache) == ["rebuilt"] * CLIENTS, "expected separate resident indexes")
        after_cold = memory(servers)
        first = servers[0]
        path_row, path_results = first.measure_search(scope, reset_peak=True)
        require(path_results == scoped_reference, "scoped result mismatch")
        pipelined_ms = pipeline(first, scope, reference, scoped_reference)
        require(state(cache)[CLIENTS:] == ["reused"] * 5, "expected concurrent requests to reuse")
        changes = []
        previous = None
        for marker in ("markaa", "markbb", "markcc"):
            changed.write_bytes(original.replace(b"search", marker.encode(), 1))
            os.utime(changed, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            updates, peak = concurrent(servers, lambda server: server.measure_search(
                None, query=marker, reset_peak=True))
            for _, hits in updates:
                require(len(hits) == 1 and marker in hits[0]["snippet"]
                        and hits[0]["path"] == fixture["changed_file"] and hits[0]["line"] == 1,
                        "updated result mismatch")
            require(updates[0][1] == updates[1][1], "concurrent rebuild mismatch")
            require(state(cache)[-CLIENTS:] == ["rebuilt"] * CLIENTS, "content change was not rebuilt")
            if previous is not None:
                _, stale = first.measure_search(None, query=previous)
                require(not stale and state(cache)[-1] == "reused", "stale term returned")
            previous = marker
            changes.append({"marker": marker, "requests": [row for row, _ in updates],
                            "sampled_total_peak_rss_kib": peak, "memory": memory(servers)})
        idle = []
        print(f"Sampling idle memory for {idle_seconds} seconds", flush=True)
        start = time.monotonic()
        for seconds in (0, idle_seconds // 2, idle_seconds):
            time.sleep(max(0, start + seconds - time.monotonic()))
            idle.append({"seconds": seconds, **memory(servers)})
        resumed, resumed_peak = concurrent(
            servers, lambda server: server.measure_search(None, query=previous, reset_peak=True))
        require(all(hits == updates[0][1] for _, hits in resumed)
                and state(cache)[-CLIENTS:] == ["reused"] * CLIENTS, "idle reuse changed results")

    changed.write_bytes(original)
    result = {"fixture": fixture, "chunks": FILES * (LINES_PER_FILE // 20),
              "limits": {"address_space_mib_per_process": LIMIT, "processes": CLIENTS,
                         "tight_address_space_mib": TIGHT_LIMIT,
                         "rebuild_address_space_mib": REBUILD_LIMIT, "timeout_s_per_response": TIMEOUT,
                         "tokio_workers": WORKERS, "core_dump_bytes": 0},
              "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
              "streaming_sha256": hashlib.sha256(streaming.read_bytes()).hexdigest(),
              "kernel": subprocess.check_output(["uname", "-r"], text=True).strip(),
              "streaming_reference": {"cold": oracle, "path": oracle_path},
              "ready": ready, "concurrent_cold": {"requests": [row for row, _ in cold],
                  "sampled_total_peak_rss_kib": cold_total_peak, "memory": after_cold},
              "scoped_reuse": path_row, "pipelined_response_ms": pipelined_ms, "changes": changes,
              "idle": idle, "resumed": {"requests": [row for row, _ in resumed],
                  "sampled_total_peak_rss_kib": resumed_peak},
              "tight_limit": limited_trial(binary, root, work / "tight", reference, TIGHT_LIMIT),
              "rebuild_limit": limited_trial(binary, root, work / "limit-rebuild", reference,
                                             REBUILD_LIMIT, changed),
              "failure_checks": failure_checks}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--streaming", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--idle-seconds", type=int, default=300)
    args = parser.parse_args()
    if args.idle_seconds < 2 or args.output.exists():
        parser.error("require unused output and at least 2 idle seconds")
    with tempfile.TemporaryDirectory(prefix="bm25-phase4-", dir=args.scratch) as directory:
        work = Path(directory)
        (work / "faults").mkdir()
        result = run(args.binary.resolve(strict=True), args.streaming.resolve(strict=True),
                     work, args.idle_seconds)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
        output.write("\n")
    print(f"Stress measurements: {args.output}")


if __name__ == "__main__":
    main()
