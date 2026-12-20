#!/usr/bin/env python3
"""Measure Phase 4.1 memory on disposable Git fixtures under Linux/glibc."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "bench-phase1"))
sys.path.insert(0, str(HERE.parent / "eval-phase2"))
from evaluate import first_difference
from run import QUERY, RUNTIME_ENV, Server, WORKERS, make_fixture

FILES = (8_192, 81_920)
LIMIT = 3072
STREAM_LIMIT = 768
RESPONSE_TIMEOUT = 90
MARKERS = (b"markaa", b"markbb")
BENCH_QUERY = f"{QUERY} markaa markbb"
SERVER_NAME = "code-bm25-mcp"
EXPECTED_FIXTURES = HERE.parents[1] / "docs/benchmarks/phase4-data"


def replace_once(path, before, after):
    source = path.read_text()
    if source.count(before) != 1:
        raise ValueError(f"{path}: expected one {before!r}")
    path.write_text(source.replace(before, after))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(work, target, *, source_root=REPO, index_report=None, prepare=None, instrument=None):
    source = work / "source"
    source.mkdir()
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copyfile(source_root / name, source / name)
    shutil.copytree(source_root / "src", source / "src")
    if prepare:
        prepare(source / "src/search/compact.rs")
    fingerprints = {str(path.relative_to(source)): digest(path)
                    for path in sorted(source.rglob("*")) if path.is_file()}

    def compile_copy(name):
        subprocess.run(["cargo", "build", "--release", "--locked", "-j", "2",
                        "--target-dir", target, "--bin", SERVER_NAME], cwd=source, check=True)
        binary = work / name
        shutil.copy2(target / "release" / SERVER_NAME, binary)
        return binary

    plain = compile_copy("stock")
    if instrument:
        instrument(source / "src/search/compact.rs")
    shutil.copyfile(HERE / "memory.rs", source / "src/phase41.rs")
    replace_once(source / "src/main.rs", "mod search;", "mod phase41;\nmod search;")
    compact = source / "src/search/compact.rs"
    with compact.open("a", encoding="utf-8") as file:
        file.write("\n" + (index_report or HERE / "memory-index.rs").read_text())
    search = source / "src/search.rs"
    replace_once(search, "        let result = self.search_snapshot(query, top_k, scope);",
                 '        let result = self.search_snapshot(query, top_k, scope);\n'
                 '        if result.is_ok() {\n'
                 '            crate::phase41::mark("search_returned");\n'
                 '            if crate::phase41::final_request() {\n'
                 '                self.index = None;\n'
                 '                crate::phase41::mark("final_release");\n'
                 '                crate::phase41::trim_after_release();\n'
                 '            }\n'
                 '        }')
    replace_once(search, "        let sources = snapshot(&self.root)?;",
                 '        crate::phase41::begin();\n'
                 '        let sources = snapshot(&self.root)?;\n'
                 '        crate::phase41::mark("post_snapshot");')
    replace_once(search, "                *slot = None;",
                 '                *slot = None;\n'
                 '                crate::phase41::mark("released");')
    replace_once(search, "                (slot.insert(replacement), IndexState::Rebuilt)",
                 '                crate::phase41::mark("built");\n'
                 '                replacement.report_memory();\n'
                 '                (slot.insert(replacement), IndexState::Rebuilt)')
    replace_once(search, "        Ok(SearchOutcome",
                 '        crate::phase41::mark("searched");\n'
                 '        Ok(SearchOutcome')
    return plain, compile_copy("instrumented"), fingerprints


def parse_trace(log):
    trace = []
    markers = list(re.finditer(r"^phase41 (.*)$", log, re.MULTILINE))
    fields = ("live_bytes", "usable_bytes", "interval_peak_live_bytes", "rss_kib",
              "pss_kib", "anonymous_kib", "private_dirty_kib", "swap_kib")
    for index, marker in enumerate(markers):
        request, stage, *values = marker[1].split()
        tail = log[marker.end():markers[index + 1].start() if index + 1 < len(markers) else None]
        xml = re.search(r"<malloc .*?</malloc>", tail, re.DOTALL)
        if xml is None:
            raise ValueError(f"missing allocator report for {request}/{stage}")
        allocator = ET.fromstring(xml[0])

        def arena(node):
            return {key: int(node.find(path).attrib["size"]) for key, path in (
                ("system_bytes", "system[@type='current']"),
                ("free_fast_bytes", "total[@type='fast']"),
                ("free_rest_bytes", "total[@type='rest']"))}

        row = {"request": int(request), "stage": stage,
               **dict(zip(fields, map(int, values), strict=True)),
               "allocator": {**arena(allocator),
                             "mmap_bytes": int(allocator.find("total[@type='mmap']").attrib["size"]),
                             "arenas": [arena(node) for node in allocator.findall("heap")]}}
        if stage == "built":
            row["buffers"] = {name: {"used_bytes": int(used), "capacity_bytes": int(capacity)}
                              for name, used, capacity in re.findall(
                                  r"^phase41-index (\w+) (\d+) (\d+)$", tail, re.MULTILINE)}
            shape = re.search(r"^phase41-shape (.*)$", tail, re.MULTILINE)[1]
            row["shape"] = dict(zip(("sources", "documents", "body_entries", "terms",
                                     "dictionary_capacity", "dictionary_entry_bytes",
                                     "document_bytes", "index_inline_bytes"),
                                    map(int, shape.split()), strict=True))
            tokens = re.search(r"^phase41-token-occurrences (\d+)$", tail, re.MULTILINE)
            if tokens is not None:
                row["shape"]["token_occurrences"] = int(tokens[1])
            if not {"sources", "source_paths", "files", "path_counts", "documents",
                    "body_counts", "terms", "document_frequency"} <= row["buffers"].keys():
                raise ValueError("incomplete index breakdown")
        trace.append(row)
    return trace


def workload(rebuilds):
    cases = [("cold", 0), ("reuse", 0)]
    for cycle in range(1, rebuilds + 1):
        cases.append(("rebuild", cycle))
        if cycle % 6 == 0 and cycle < rebuilds:
            cases.append(("reuse", cycle))
    return cases + [("final_reuse", rebuilds)]


def equivalent(expected, actual):
    difference = first_difference(expected, actual)
    if difference is not None:
        raise ValueError(f"search result mismatch: {difference}")


def run_fixture(work, size, stock, instrumented, streaming, rebuilds, repetitions, *,
                make_input=make_fixture, extra_trials=None, variant_stages=()):
    root, fixture = make_input(work, "large", file_count=size)
    if make_input is make_fixture and size == FILES[0]:
        historical = json.loads((EXPECTED_FIXTURES / "run.json").read_text())["fixtures"]["large"]
        expected_sha = historical["fixture_sha256"]
    elif make_input is make_fixture and size == FILES[1]:
        expected_sha = json.loads((EXPECTED_FIXTURES / "stress.json").read_text())["fixture"]["fixture_sha256"]
    else:
        expected_sha = fixture["fixture_sha256"]
    if fixture["fixture_sha256"] != expected_sha:
        raise ValueError("fixture differs from Phase 4")
    path = root / fixture["changed_file"]
    original, stamp = path.read_bytes(), path.stat()

    def edit(cycle):
        marker = MARKERS[cycle % len(MARKERS)]
        path.write_bytes(original.replace(b"search", marker, 1))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if (path.stat().st_size, path.stat().st_mtime_ns) != (stamp.st_size, stamp.st_mtime_ns):
            raise ValueError("edit changed size or mtime")

    RUNTIME_ENV.pop("BM25_PHASE41_FINAL_REQUEST", None)
    for key in tuple(RUNTIME_ENV):
        if key.startswith("MALLOC_") or key in ("GLIBC_TUNABLES", "LD_PRELOAD"):
            del RUNTIME_ENV[key]
    references = []
    with Server(streaming, root, work / "streaming", STREAM_LIMIT, RESPONSE_TIMEOUT) as server:
        server.initialize()
        for cycle, marker in enumerate(MARKERS):
            edit(cycle)
            row, results = server.measure_search(None, query=BENCH_QUERY, reset_peak=True)
            if not any(result["path"] == fixture["changed_file"] and result["line"] == 1
                       and marker.decode() in result["snippet"] for result in results):
                raise ValueError("missing fresh marker in streaming reference")
            references.append({"measurement": row, "results": results})
    if server.proc.returncode != 0:
        raise ValueError(f"streaming exited with {server.proc.returncode}: {server.stderr}")

    cases = workload(rebuilds)
    runs = []
    binaries = [("stock", stock)] + [("instrumented", instrumented)] * repetitions
    for number, (mode, binary) in enumerate(binaries):
        print(f"{size:,} files: {mode} run {number + 1}/{len(binaries)}", flush=True)
        cache = work / f"cache-{number}"
        RUNTIME_ENV["BM25_PHASE41_FINAL_REQUEST"] = str(len(cases))
        requests = []
        with Server(binary, root, cache, LIMIT, RESPONSE_TIMEOUT) as server:
            server.initialize()
            for request, (kind, cycle) in enumerate(cases, 1):
                if kind in ("cold", "rebuild"):
                    edit(cycle)
                if kind == "final_reuse":
                    time.sleep(3)
                row, results = server.measure_search(None, query=BENCH_QUERY, reset_peak=True)
                equivalent(references[cycle % len(MARKERS)]["results"], results)
                requests.append({"request": request, "kind": kind, "rebuild": cycle, **row})
        if server.proc.returncode != 0:
            raise ValueError(f"{mode} exited with {server.proc.returncode}: {server.stderr}")
        usage = cache / SERVER_NAME / "usage.ndjson"
        states = [json.loads(line)["index"] for line in usage.read_text().splitlines()]
        expected_states = ["rebuilt" if kind in ("cold", "rebuild") else "reused" for kind, _ in cases]
        if states != expected_states:
            raise ValueError(f"{mode}: unexpected index states: {states}")
        trace = parse_trace(server.stderr) if mode == "instrumented" else []
        trim_return = None
        if mode == "instrumented":
            expected_stages = []
            for request, (kind, _) in enumerate(cases, 1):
                stages = ["pre_snapshot", "post_snapshot"]
                if kind in ("cold", "rebuild"):
                    stages.extend(("released", *variant_stages, "built"))
                stages.extend(("searched", "search_returned"))
                if kind == "final_reuse":
                    stages.extend(("final_release", "final_trim"))
                expected_stages.extend((request, stage) for stage in stages)
            if [(row["request"], row["stage"]) for row in trace] != expected_stages:
                raise ValueError("unexpected instrumentation stages")
            trim_return = int(re.search(r"^phase41-trim ([01])$", server.stderr, re.MULTILINE)[1])
        runs.append({"mode": mode, "requests": requests, "stages": trace,
                     "index_states": states, "trim_return": trim_return,
                     "exit_peak_rss_kib": server.usage.ru_maxrss})
    result = {"fixture": fixture, "rebuilds": rebuilds, "references": references, "runs": runs}
    if extra_trials is not None:
        result["short_trials"] = extra_trials(work, root, edit, cases, references)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streaming", type=Path, required=True, help="Phase 3 streaming MCP binary")
    parser.add_argument("--output", type=Path, required=True, help="new measurement JSON path")
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--target", type=Path, default=REPO / "target/phase41")
    parser.add_argument("--files", type=int, nargs="+", choices=(128, *FILES), default=FILES,
                        help="128 for smoke tests, otherwise Phase 4 input sizes")
    parser.add_argument("--rebuilds", type=int, default=20)
    parser.add_argument("--repetitions", type=int, default=2, help="fresh instrumented processes per size")
    args = parser.parse_args()
    if not (1 <= args.rebuilds <= 40 and 1 <= args.repetitions <= 4):
        parser.error("require 1–40 rebuilds and 1–4 instrumented runs")
    if args.output.exists() or not args.streaming.is_file():
        parser.error("require a new output path and an existing streaming binary")
    streaming = args.streaming.resolve()
    with tempfile.TemporaryDirectory(prefix="bm25-phase41-", dir=args.scratch) as temporary:
        work = Path(temporary)
        stock, instrumented, source = build(work, args.target.resolve())
        result = {
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "platform": platform.platform(), "libc": platform.libc_ver(),
            "cpu_model": next(line.split(": ", 1)[1] for line in
                              Path("/proc/cpuinfo").read_text().splitlines()
                              if line.startswith("model name")),
            "cpu_affinity": sorted(os.sched_getaffinity(0)),
            "scratch_filesystem": subprocess.check_output(
                ["stat", "-f", "-c", "%T", work], text=True).strip(),
            "rust": subprocess.check_output(["rustc", "-Vv"], text=True),
            "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
            "source_sha256": source,
            "instrumentation_sha256": {name: digest(HERE / name)
                                       for name in ("memory.py", "memory.rs", "memory-index.rs")},
            "binaries_sha256": {binary.name: digest(binary) for binary in (stock, instrumented, streaming)},
            "limits": {"address_space_mib": LIMIT, "streaming_address_space_mib": STREAM_LIMIT,
                       "timeout_seconds_per_response": RESPONSE_TIMEOUT, "tokio_workers": WORKERS,
                       "simultaneous_servers": 1},
            "query": BENCH_QUERY, "final_idle_seconds": 3, "inputs": [],
        }
        for size in args.files:
            fixture_work = work / str(size)
            fixture_work.mkdir()
            result["inputs"].append(run_fixture(
                fixture_work, size, stock, instrumented, streaming, args.rebuilds, args.repetitions))
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, separators=(",", ":"))
        output.write("\n")


if __name__ == "__main__":
    main()
