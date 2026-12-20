#!/usr/bin/env python3
"""Run the Phase 1 MCP benchmark, including an optional instrumented build."""

import argparse
import csv
import hashlib
import io
import json
import os
import platform
import select
import shutil
import struct
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parents[1]
BASELINE_REVISION = "c7054cea6657895475a3d84a4e30e986f67afc44"
MIB = 1024 * 1024
IDLE_SECONDS = 0.2
WORKERS = 2
SYNTHETIC_FILES = {"medium": 512, "large": 8192}
LINES_PER_FILE = 120
QUERY = "search index"
TOP_K = 8
TICKS = os.sysconf("SC_CLK_TCK")
GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "LC_ALL": "C",
}
RUNTIME_ENV = {**GIT_ENV, "TOKIO_WORKER_THREADS": str(WORKERS)}
RUNTIME_ENV.pop("RUST_BACKTRACE", None)


def git(*args, cwd=REPO):
    return subprocess.check_output(["git", *args], cwd=cwd, env=GIT_ENV)


def export_revision(revision, destination):
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(git("archive", revision))) as archive:
        archive.extractall(destination, filter="data")


def build_binaries(revision, work, target, with_trace):
    source = work / "source"
    export_revision(revision, source)
    variants = ["release", "trace"] if with_trace else ["release"]
    for variant in variants:
        if variant == "trace":
            git("apply", "--check", str(SCRIPTS / "instrument.patch"), cwd=source)
            git("apply", str(SCRIPTS / "instrument.patch"), cwd=source)
            shutil.copyfile(SCRIPTS / "trace.rs", source / "src/trace.rs")
        subprocess.run(
            ["cargo", "build", "--release", "--locked", "--target-dir", str(target)],
            cwd=source, check=True,
        )
        shutil.copy2(target / "release/code-bm25-mcp", work / variant)
    return variants


def make_fixture(work, size, *, file_count=None, vocabulary_period=None):
    root = work / size
    if size == "project":
        export_revision(BASELINE_REVISION, root)
        changed, scope = "src/search.rs", "src"
    else:
        root.mkdir()
        for group in range(16):
            (root / f"group-{group:02}").mkdir()
        for file_no in range(SYNTHETIC_FILES[size] if file_count is None else file_count):
            path = root / f"group-{file_no % 16:02}/module-{file_no:05}.rs"
            vocabulary_id = file_no if vocabulary_period is None else file_no % vocabulary_period
            lines = [
                f"// {vocabulary_id:05}:{line_no:03} "
                + ("search index cache " if file_no % 5 == 0 else "parse source buffer ")
                + f"worker_{(file_no + line_no) % 128:03} commitManifest read_file\n"
                for line_no in range(LINES_PER_FILE)
            ]
            path.write_text("".join(lines), encoding="ascii")
        changed, scope = "group-00/module-00000.rs", "group-00"
    git("init", "-q", "--template=", cwd=root)
    git("-c", "core.autocrlf=false", "add", "-f", "--", ".", cwd=root)
    files = [os.fsdecode(p) for p in git("ls-files", "-z", cwd=root).split(b"\0") if p]
    digest = hashlib.sha256()
    total_bytes = 0
    for path in files:
        data = (root / path).read_bytes()
        total_bytes += len(data)
        digest.update(os.fsencode(path) + b"\0" + hashlib.sha256(data).digest())
    return root, {
        "files": len(files), "source_bytes": total_bytes, "fixture_sha256": digest.hexdigest(),
        "path": scope, "changed_file": changed,
    }


def proc_metrics(pid):
    proc = Path(f"/proc/{pid}")
    status = (proc / "status").read_text().splitlines()
    metrics = {line.split(":")[0]: int(line.split()[1]) for line in status
               if line.startswith(("VmRSS:", "VmHWM:", "VmSize:"))}
    for line in (proc / "io").read_text().splitlines():
        key, value = line.split(": ")
        if key in {"rchar", "wchar", "read_bytes", "write_bytes"}:
            metrics[key] = int(value)
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    # Fields 14 through 17 are user/system ticks for the process and waited children.
    metrics["cpu_ms"] = 1000 * sum(map(int, stat[11:15])) / TICKS
    return metrics


class ServerExit(Exception):
    pass


class Server:
    def __init__(self, binary, root, cache, limit_mib, timeout):
        self.binary = binary
        self.root = root
        self.cache = cache
        self.limit_mib = limit_mib
        self.timeout = timeout
        self.buffer = bytearray()
        self.request_id = 0
        self.stderr = ""

    def __enter__(self):
        self.log = tempfile.TemporaryFile()
        self.started = time.perf_counter_ns()
        limit = self.limit_mib * MIB
        self.proc = subprocess.Popen(
            ["prlimit", f"--as={limit}:{limit}", "--core=0:0", "--", self.binary],
            cwd=self.root, env={**RUNTIME_ENV, "XDG_CACHE_HOME": str(self.cache)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
        )
        return self

    def __exit__(self, *_):
        self.proc.stdin.close()
        deadline = time.monotonic() + 5
        while True:
            pid, status, usage = os.wait4(self.proc.pid, os.WNOHANG)
            if pid:
                break
            if time.monotonic() >= deadline:
                try:
                    os.kill(self.proc.pid, 9)
                except ProcessLookupError:
                    pass
                pid, status, usage = os.wait4(self.proc.pid, 0)
                break
            time.sleep(0.01)
        self.proc.returncode = os.waitstatus_to_exitcode(status)
        self.usage = usage
        self.proc.stdout.close()
        self.log.seek(0)
        self.stderr = self.log.read().decode(errors="replace")
        self.log.close()

    def send(self, method, params, *, notification=False):
        request_id = self.send_request(method, params, notification=notification)
        if request_id is None:
            return None
        response = self.receive(method)
        if response.get("id") != request_id or "error" in response:
            raise ValueError(f"unexpected MCP response: {response}")
        return response["result"]

    def send_request(self, method, params, *, notification=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self.request_id += 1
            payload["id"] = self.request_id
        try:
            self.proc.stdin.write(json.dumps(payload).encode() + b"\n")
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            raise ServerExit("server closed stdin") from exc
        return payload.get("id")

    def receive(self, method):
        deadline = time.monotonic() + self.timeout
        while b"\n" not in self.buffer:
            remaining = max(0, deadline - time.monotonic())
            if not select.select([self.proc.stdout], [], [], remaining)[0]:
                raise TimeoutError(f"{method} exceeded {self.timeout} seconds")
            data = os.read(self.proc.stdout.fileno(), 65536)
            if not data:
                raise ServerExit("server closed stdout")
            self.buffer.extend(data)
        line, _, self.buffer = self.buffer.partition(b"\n")
        return json.loads(line)

    def initialize(self):
        self.send("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "phase1-benchmark", "version": "1"},
        })
        self.startup_ms = (time.perf_counter_ns() - self.started) / 1e6
        self.ready = proc_metrics(self.proc.pid)
        self.send("notifications/initialized", {}, notification=True)
        time.sleep(IDLE_SECONDS)
        self.idle = proc_metrics(self.proc.pid)

    def measure_search(self, scope, *, query=QUERY, top_k=TOP_K, reset_peak=False):
        """Measure an MCP request without assuming any index or cache format."""
        args = {"query": query, "top_k": top_k}
        if scope:
            args["path"] = scope
        if reset_peak:
            Path(f"/proc/{self.proc.pid}/clear_refs").write_text("5\n")
        before = proc_metrics(self.proc.pid)
        started = time.perf_counter_ns()
        response = self.send("tools/call", {"name": "search_code", "arguments": args})
        wall_ms = (time.perf_counter_ns() - started) / 1e6
        after = proc_metrics(self.proc.pid)
        if response.get("isError"):
            raise ValueError(f"search failed: {response}")
        results = json.loads(response["content"][0]["text"])
        time.sleep(IDLE_SECONDS)
        idle_after = proc_metrics(self.proc.pid)
        return {
            "startup_ms": round(self.startup_ms, 3), "ready_rss_kib": self.ready["VmRSS"],
            "idle_rss_kib": self.idle["VmRSS"], "before_rss_kib": before["VmRSS"],
            "after_rss_kib": after["VmRSS"], "after_idle_rss_kib": idle_after["VmRSS"],
            "peak_rss_kib": after["VmHWM"], "after_vmsize_kib": after["VmSize"],
            "wall_ms": round(wall_ms, 3), "cpu_ms": round(after["cpu_ms"] - before["cpu_ms"], 3),
            **{key: after[key] - before[key] for key in ("rchar", "wchar", "read_bytes", "write_bytes")},
            "results": len(results),
            "result_sha256": hashlib.sha256(json.dumps(results, sort_keys=True).encode()).hexdigest(),
        }, results

    def search(self, scope):
        row, results = self.measure_search(scope)
        assert 0 < len(results) <= TOP_K, results
        assert not scope or all(r["path"] == scope or r["path"].startswith(scope + "/")
                                for r in results), results
        usage_file = self.cache / "code-bm25-mcp/usage.ndjson"
        usage = json.loads(usage_file.read_text().splitlines()[-1])
        assert usage["results"] == len(results) and usage["top_k"] == TOP_K, usage
        cache_path, = usage_file.parent.glob("*.json")
        return {**row, "cache_bytes": cache_path.stat().st_size,
                "usage_bytes": usage_file.stat().st_size, "index_state": usage["index"]}


def run_suite(binary, root, cache, fixture, limit, timeout):
    rows, profiles = {}, {}

    def search(scenarios):
        name = "initialize"
        try:
            with Server(binary, root, cache, limit, timeout) as server:
                server.initialize()
                for name, scope, expected_state in scenarios:
                    row = server.search(scope)
                    if row["index_state"] != expected_state:
                        raise ValueError(f"{name}: expected {expected_state}, got {row['index_state']}")
                    rows[name] = row
        except (ServerExit, TimeoutError) as exc:
            raise RuntimeError(f"{name} at {limit} MiB: {exc}; exit={server.proc.returncode}; "
                               f"peak RSS={server.usage.ru_maxrss} KiB; {server.stderr.strip()}") from exc
        if server.proc.returncode != 0:
            raise ValueError(f"server exit {server.proc.returncode}: {server.stderr}")
        if binary.name == "trace":
            data = [json.loads(line.removeprefix("phase1 ")) for line in server.stderr.splitlines()
                    if line.startswith("phase1 ")]
            profiles.update((name, profile) for (name, _, _), profile in zip(scenarios, data, strict=True))

    search([("cold", None, "rebuilt")])
    search([("reuse", None, "reused"), ("reuse_same_process", None, "reused")])
    changed = root / fixture["changed_file"]
    original = changed.read_bytes()
    try:
        first_line, separator, rest = original.partition(b"\n")
        changed.write_bytes(first_line + b" // phase1 one-file change" + separator + rest)
        search([("changed", None, "rebuilt")])
    finally:
        changed.write_bytes(original)
    cache_path, = (cache / "code-bm25-mcp").glob("*.json")
    cache_path.unlink()
    search([("path_cold", fixture["path"], "rebuilt")])
    search([("path_reuse", fixture["path"], "reused")])
    with cache_path.open("r+b") as handle:
        handle.truncate(cache_path.stat().st_size // 2)
    search([("corrupt", None, "rebuilt")])
    for scenario in ("reuse", "reuse_same_process", "corrupt"):
        assert rows[scenario]["result_sha256"] == rows["cold"]["result_sha256"], scenario
    assert rows["path_cold"]["result_sha256"] == rows["path_reuse"]["result_sha256"]
    return rows, profiles


def limited_search(binary, root, cache, limit, timeout):
    attempts = []
    for scenarios in (("cold",), ("reuse", "reuse_same_process")):
        name = "initialize"
        with Server(binary, root, cache, limit, timeout) as server:
            started = time.perf_counter_ns()
            try:
                server.initialize()
                for name in scenarios:
                    started = time.perf_counter_ns()
                    attempts.append({"scenario": name, "status": "ok", **server.search(None)})
            except ServerExit:
                attempts.append({
                    "scenario": name, "status": "server_exit",
                    "wall_ms": round((time.perf_counter_ns() - started) / 1e6, 3),
                })
        attempts[-1].update({
            "exit_code": server.proc.returncode,
            "process_max_rss_kib": server.usage.ru_maxrss,
            "lifetime_cpu_ms": round(1000 * (server.usage.ru_utime + server.usage.ru_stime), 3),
            "stderr": server.stderr.strip(),
        })
        if server.proc.returncode:
            break
    return {"limit_mib": limit, "attempts": attempts}


def write_csv(path, rows):
    if rows:
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default=BASELINE_REVISION)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", nargs="+", choices=["project", *SYNTHETIC_FILES],
                        default=["project", *SYNTHETIC_FILES])
    parser.add_argument("--repetitions", type=int, default=5, help="0 runs only the memory-limit test")
    parser.add_argument("--profile-repetitions", type=int, default=2)
    parser.add_argument("--limit-mib", type=int, default=3072)
    parser.add_argument("--fault-limit-mib", type=int, default=1536, help="0 disables the large memory-limit test")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--scratch", type=Path, help="parent of the disposable benchmark directory")
    args = parser.parse_args()
    if not (platform.system() == "Linux" and struct.calcsize("P") == 8):
        parser.error("64-bit Linux is required for /proc and the trace clock")
    if not (0 <= args.profile_repetitions <= args.repetitions):
        parser.error("require 0 <= profile repetitions <= repetitions")
    if args.repetitions == 0 and (args.sizes != ["large"] or not args.fault_limit_mib):
        parser.error("memory-limit-only mode requires --sizes large and a positive fault limit")
    if len(set(args.sizes)) != len(args.sizes):
        parser.error("sizes must be unique")
    if not (0 <= args.fault_limit_mib <= args.limit_mib and args.limit_mib > 0 and args.timeout > 0):
        parser.error("require 0 <= fault limit <= main limit, and positive main limit and timeout")
    if args.output.exists():
        parser.error("--output must name a new directory")

    revision = git("rev-parse", "--verify", f"{args.revision}^{{commit}}").decode().strip()
    samples, stages, fixtures, failures = [], [], {}, {}
    with tempfile.TemporaryDirectory(prefix="code-bm25-phase1-", dir=args.scratch) as tmp:
        work = Path(tmp).resolve()
        variants = build_binaries(revision, work, REPO / "target/bench-phase1", args.profile_repetitions)
        filesystem = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", work], text=True).strip()
        for size in args.sizes:
            root, fixtures[size] = make_fixture(work, size)
            fingerprints = {}
            for variant in variants:
                repeats = args.repetitions if variant == "release" else args.profile_repetitions
                for repeat in range(1, repeats + 1):
                    print(f"{size} {variant} {repeat}/{repeats}", flush=True)
                    with tempfile.TemporaryDirectory(dir=work, prefix="cache-") as cache:
                        rows, profiles = run_suite(work / variant, root, Path(cache), fixtures[size],
                                                   args.limit_mib, args.timeout)
                    for name, row in rows.items():
                        key = {"size": size, "variant": variant, "repeat": repeat, "scenario": name}
                        samples.append({**key, **row})
                        sha = row["result_sha256"]
                        assert sha == fingerprints.setdefault(name, sha), (size, variant, repeat, name)
                    for name, profile in profiles.items():
                        for stage, metrics in profile["stages"]:
                            stages.append({"size": size, "repeat": repeat, "scenario": name, "stage": stage,
                                           **profile["corpus"], **metrics})
            if size == "large" and args.fault_limit_mib:
                print(f"{size} release limited to {args.fault_limit_mib} MiB", flush=True)
                with tempfile.TemporaryDirectory(dir=work, prefix="cache-limited-") as cache:
                    failures[size] = limited_search(work / "release", root, Path(cache), args.fault_limit_mib,
                                                    args.timeout)
            shutil.rmtree(root)

    cpu_info = Path("/proc/cpuinfo").read_text().splitlines()
    metadata = {
        "revision": revision, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": platform.platform(), "python": platform.python_version(),
        "cpu": next((line.split(":", 1)[1].strip() for line in cpu_info if line.startswith("model name")), None),
        "visible_cpus": len(os.sched_getaffinity(0)), "filesystem": filesystem,
        "tools": {command: subprocess.check_output([command, "--version"], text=True).strip()
                  for command in ("git", "rustc", "cargo")},
        "clock_ticks_per_second": TICKS, "tokio_workers": WORKERS, "idle_seconds": IDLE_SECONDS,
        "repetitions": args.repetitions, "profile_repetitions": args.profile_repetitions,
        "limit_mib": args.limit_mib, "timeout_seconds": args.timeout,
        "host_memtotal_kib": int(Path("/proc/meminfo").read_text().splitlines()[0].split()[1]),
        "query": QUERY, "top_k": TOP_K, "synthetic_lines_per_file": LINES_PER_FILE,
        "fixtures": fixtures, "memory_limit_test": failures,
    }
    args.output.mkdir(parents=True, exist_ok=False)
    write_csv(args.output / "requests.csv", samples)
    write_csv(args.output / "stages.csv", stages)
    (args.output / "run.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"{len(samples)} requests, {len(stages)} stage rows: {args.output}")


if __name__ == "__main__":
    main()
