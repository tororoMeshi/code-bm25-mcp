#!/usr/bin/env python3
"""Compare the frozen search binaries in a delegated cgroup v2 scope."""

import argparse
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench-phase724"))
from measure import MARKERS, MIB, bench, db_path, publish, reference
from cache import evict
from run import ServerExit

SIZES = (10000, 81920)
MEMORY_FIELDS = ("anon", "file", "shmem", "kernel", "slab_reclaimable",
                 "slab_unreclaimable", "workingset_refault_file", "pgmajfault")


def counters(path):
    return {key: int(value) for key, value in
            (line.split() for line in path.read_text().splitlines())}


def snapshot(group):
    result = {name: int((group / f"memory.{name}").read_text())
              for name in ("current", "peak")}
    stat = counters(group / "memory.stat")
    result.update({key: stat[key] for key in MEMORY_FIELDS if key in stat})
    result["events"] = counters(group / "memory.events")
    result["cpu"] = counters(group / "cpu.stat")
    io_stat = group / "io.stat"
    result["io"] = io_stat.read_text().splitlines() if io_stat.exists() else None
    return result


def scope():
    location = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
    parent = Path("/sys/fs/cgroup") / location.lstrip("/")
    if not parent.name.endswith(".scope") or not {"memory", "cpu"} <= set(
        (parent / "cgroup.controllers").read_text().split()
    ):
        raise ValueError("run in a systemd user scope with Delegate=yes")
    control = parent / "controller"
    control.mkdir()
    (control / "cgroup.procs").write_text(str(os.getpid()))
    (parent / "cgroup.subtree_control").write_text("+memory +cpu")
    (control / "memory.max").write_text(str(1024 * MIB))
    (control / "memory.swap.max").write_text("0")
    return parent, control


def make_shared_shape(work):
    root = work / "large"
    root.mkdir()
    for group in range(16):
        (root / f"group-{group:02}").mkdir()
    for number in range(10000):
        line_count = 384 if number < 6000 else 1024 if number < 9000 else 2384
        content = "search index cache " if number % 5 == 0 else "parse source buffer "
        rows = (f"// {number:05}:{line:04} {content}"
                f"worker{(number + line) % 128:03} commitManifest read_file\n"
                for line in range(line_count))
        (root / f"group-{number % 16:02}/module-{number:05}.rs").write_text(
            "".join(rows), encoding="ascii")
    bench.git("init", "-q", "--template=", cwd=root)
    bench.git("-c", "core.autocrlf=false", "add", "-f", "--", ".", cwd=root)
    paths = bench.phase722.fixture_paths(root)
    fingerprint = hashlib.sha256()
    source_bytes = max_file = max_line = 0
    for path in paths:
        data = (root / path).read_bytes()
        fingerprint.update(os.fsencode(path) + b"\0" + hashlib.sha256(data).digest())
        source_bytes += len(data)
        max_file = max(max_file, len(data))
        max_line = max(max_line, max(map(len, data.splitlines())))
    return root, {"files": len(paths), "source_bytes": source_bytes,
                  "fixture_sha256": fingerprint.hexdigest(),
                  "changed_file": "group-00/module-00000.rs",
                  "lines_per_file": [384, 1024, 2384],
                  "max_file_bytes": max_file, "max_line_bytes": max_line}


def fixture(work, size):
    path = work / "fixture.json"
    if not path.exists():
        work.mkdir(exist_ok=False)
        if size == 81920:
            root, info, *_ = bench.fixture_data(work, size)
        else:
            root, info = make_shared_shape(work)
        changed = root / info["changed_file"]
        (work / "original").write_bytes(changed.read_bytes())
        info["original_mtime_ns"] = changed.stat().st_mtime_ns
        if size == 81920:
            info.update(lines_per_file=[120], max_file_bytes=8280, max_line_bytes=68)
        publish(path, info)
    info = json.loads(path.read_text())
    return work / "large", info, (work / "original").read_bytes()


def set_marker(source, marker):
    root, info, original = source
    changed = root / info["changed_file"]
    changed.write_bytes(original.replace(b"search", marker, 1))
    os.utime(changed, ns=(info["original_mtime_ns"],) * 2)
    if changed.stat().st_size != len(original) or changed.stat().st_mtime_ns != info["original_mtime_ns"]:
        raise ValueError("same-size, same-mtime edit failed")


def contained_server(group):
    # The child moves before exec. The controller and its sampler remain outside.
    class Server(bench.Server):
        def __enter__(self):
            self.log = tempfile.TemporaryFile()
            self.started = time.perf_counter_ns()
            limit = self.limit_mib * MIB
            self.proc = subprocess.Popen(
                ["/bin/sh", "-c", 'printf "%s" "$$" > "$1" || exit 125; shift; exec "$@"',
                 "enter-cgroup", group / "cgroup.procs", "prlimit", f"--as={limit}:{limit}",
                 "--core=0:0", "--", self.binary], cwd=self.root,
                env={**bench.RUNTIME_ENV, "XDG_CACHE_HOME": str(self.cache)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log)
            return self

    return Server


class Sampler:
    def __init__(self, group, caches):
        self.group = group
        self.caches = caches
        self.maximum = {}
        self.journal = [0 for _ in caches]
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.sample)

    def sample(self):
        while not self.done.is_set():
            stat = counters(self.group / "memory.stat")
            for key in ("anon", "file", "kernel", "slab_reclaimable", "slab_unreclaimable"):
                self.maximum[key] = max(self.maximum.get(key, 0), stat.get(key, 0))
            for i, cache in enumerate(self.caches):
                db = db_path(cache)
                if db:
                    try:
                        size = db.with_name("index.sqlite-journal").stat().st_size
                        self.journal[i] = max(self.journal[i], size)
                    except FileNotFoundError:
                        pass
            self.done.wait(0.05)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()


def case(server, backend, kind, cycle, expected, source, trace, changes):
    marker = MARKERS[(cycle + source[1].get("marker_offset", 0)) % 2]
    return bench.request(server, backend, kind, expected.copy(), marker.decode(),
                         trace, marker, source[1]["changed_file"],
                         expected_changes=changes)


def run_trial(args, parent, control, sources, label, variant, limit, *, refs, idle=0, edits=3):
    group = parent / label
    group.mkdir()
    (group / "memory.max").write_text(str(limit * MIB))
    (group / "memory.swap.max").write_text("0")
    (group / "memory.oom.group").write_text("1")
    (group / "cpu.max").write_text("200000 100000")
    args.output.mkdir(parents=True, exist_ok=True)
    destination = args.output / f"{label}.json"
    backend = "stock" if variant == "stock" else "disk"
    binary = args.binaries / ("stock" if variant == "stock" else "delta")
    result = {"label": label, "variant": variant, "memory_max_mib": limit,
              "cpu_max": (group / "cpu.max").read_text().strip(), "swap_max": 0,
              "fixtures": [source[1] for source in sources], "requests": [], "exit_codes": [],
              "cold": [], "started_utc": datetime.now(timezone.utc).isoformat()}
    for source in {source[0]: source for source in sources}.values():
        set_marker(source, MARKERS[source[1].get("marker_offset", 0)])
        root = source[0]
        paths = bench.phase722.fixture_paths(root)
        evict([root / path for path in paths] + [root / ".git/index"])
        result["cold"].append(bench.phase722.cache_sample(root, paths))
    result["controller_before"] = snapshot(control)
    result["search_before"] = snapshot(group)
    try:
        with tempfile.TemporaryDirectory(dir=args.scratch, prefix="cache-") as temporary:
            work = Path(temporary)
            caches = [work / f"cache-{i if args.pair == 'different' else 0}"
                      for i in range(len(sources))]
            traces = [work / f"trace-{i}.ndjson" for i in range(len(sources))]
            with patch.object(bench, "Server", contained_server(group)), patch.object(bench, "db_path", db_path):
                with Sampler(group, caches) as sampler:
                    try:
                        with ExitStack() as stack, ThreadPoolExecutor(max_workers=len(sources)) as pool:
                            servers = [stack.enter_context(bench.start(binary, source[0], cache, backend,
                                                                       BM25_DIFF_TRACE=trace))
                                       for source, cache, trace in zip(sources, caches, traces, strict=True)]
                            members = {int(pid) for pid in (group / "cgroup.procs").read_text().split()}
                            if any(server.proc.pid not in members for server in servers):
                                raise ValueError("search server is outside the measured cgroup")

                            def search(kind, cycle, changes):
                                shared_index = args.pair == "same" and len(servers) == 2
                                effective = None if shared_index else changes
                                pending = [pool.submit(case, server, backend, kind, cycle, refs[i],
                                                       sources[i], traces[i], effective)
                                           for i, server in enumerate(servers)]
                                replies = [future.result() for future in pending]
                                if shared_index and backend == "disk" and sum(
                                    reply["stages"]["retokenized"] for reply in replies
                                ) != changes:
                                    raise ValueError(f"shared-scope {kind}: unexpected retokenization count")
                                for i, (reply, cache) in enumerate(zip(replies, caches, strict=True)):
                                    refs[i].setdefault(reply["case"], reply["result_sha256"])
                                    db = db_path(cache)
                                    if db:
                                        stat = db.stat()
                                        reply["db_bytes"] = stat.st_size
                                        reply["db_allocated_bytes"] = stat.st_blocks * 512
                                result["requests"].append({"kind": kind, "cycle": cycle,
                                                           "clients": replies, "search": snapshot(group)})
                                publish(destination, result)

                            search("initial", 0, sources[0][1]["files"])
                            for _ in range(4):
                                search("reuse", 0, 0)
                            for cycle in range(1, edits + 1):
                                for source in {source[0]: source for source in sources}.values():
                                    set_marker(source, MARKERS[(cycle + source[1].get("marker_offset", 0)) % 2])
                                search("edit", cycle, 1)
                            if idle:
                                started = time.monotonic()
                                time.sleep(idle)
                                result["idle_seconds"] = time.monotonic() - started
                                result["idle"] = snapshot(group)
                                search("resume", edits, 0)
                        result["exit_codes"] = [server.proc.returncode for server in servers]
                        for i, (source, cache) in enumerate(zip(sources, caches, strict=True)):
                            with bench.start(binary, source[0], cache, backend,
                                             BM25_DIFF_TRACE=traces[i]) as server:
                                reply = case(server, backend, "restart", edits, refs[i],
                                             source, traces[i], 0)
                                result["requests"].append({"kind": "restart", "cycle": edits,
                                                           "clients": [reply], "search": snapshot(group)})
                            result["exit_codes"].append(server.proc.returncode)
                    except (ValueError, OSError, TimeoutError, ServerExit) as error:
                        result["error"] = str(error)[:1200]
                        result["exit_codes"] = [server.proc.returncode for server in locals().get("servers", [])]
                        result["stderr"] = [server.stderr[-300:] for server in locals().get("servers", [])]
                result["sampled_component_peaks"] = sampler.maximum
                result["sampled_journal_max_bytes"] = sampler.journal
    finally:
        result["search_after"] = snapshot(group)
        result["controller_after"] = snapshot(control)
        result["finished_utc"] = datetime.now(timezone.utc).isoformat()
        publish(destination, result)
        group.rmdir()
    print(f"{label}: {len(result['requests'])} steps, events={result['search_after']['events']}", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binaries", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--files", type=int, choices=SIZES, required=True)
    parser.add_argument("--limits", type=int, nargs="+", default=[512, 768, 1024])
    parser.add_argument("--variants", nargs="+", choices=("stock", "sqlite"), default=["stock", "sqlite"])
    parser.add_argument("--edits", type=int, default=3)
    parser.add_argument("--idle", type=float, default=0)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--pair", choices=("same", "different"))
    parser.add_argument("--tag", help="distinguish an additional run in the same output directory")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    args.scratch = args.scratch.resolve()
    args.output = args.output.resolve()
    args.binaries = args.binaries.resolve()
    parent, control = scope()
    args.output.mkdir(parents=True, exist_ok=True)
    args.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    before = snapshot(control)
    started = time.monotonic()
    primary = fixture(args.scratch / f"input-{args.files}", args.files)
    sources = [primary]
    if args.pair == "same":
        sources.append(primary)
    if args.pair == "different":
        other_root, other_info, other_original = fixture(args.scratch / f"other-{args.files}", args.files)
        sources.append((other_root, {**other_info, "marker_offset": 1}, other_original))
    scenario = "prepare" if args.prepare_only else args.tag or args.pair or "matrix"
    publish(args.output / f"setup-{args.files}-{scenario}.json", {
        "phase6_revision": bench.REVISION, "system": platform.uname()._asdict(),
        "cgroup": str(parent), "fixtures": [source[1] for source in sources],
        "binary_sha256": {name: bench.digest(args.binaries / name) for name in ("stock", "delta")},
        "prototype_sha256": (args.binaries / "prototype.sha256").read_text().strip(),
        "controller_before": before, "controller_after": snapshot(control),
        "elapsed_s": time.monotonic() - started})
    if args.prepare_only:
        return
    if args.files == 81920:
        expected = reference(args.files)
    else:
        baseline = args.output / "reference-10000.json"
        if not baseline.exists():
            built = {}
            result = run_trial(args, parent, control, sources[:1], "reference-10000", "stock", 2048,
                               refs=[built], edits=1)
            if "error" in result or set(built) != {marker.decode() for marker in MARKERS}:
                raise ValueError("could not establish the Phase 6 reference")
            result["reference"] = built
            publish(baseline, result)
        expected = json.loads(baseline.read_text())["reference"]
    for iteration in range(1, args.repeat + 1):
        matrix = [(limit, variant) for limit in args.limits for variant in args.variants]
        if iteration % 2 == 0:
            matrix.reverse()
        for limit, variant in matrix:
            label = f"{args.files}-{limit}-{variant}-{args.pair or 'single'}-{iteration}"
            if args.tag:
                label += f"-{args.tag}"
            run_trial(args, parent, control, sources, label, variant, limit,
                      refs=[expected.copy() for _ in sources], idle=args.idle, edits=args.edits)


if __name__ == "__main__":
    main()
