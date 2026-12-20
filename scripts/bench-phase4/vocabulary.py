#!/usr/bin/env python3
"""Compare packed vocabularies and repeat the Phase 4.1 workload."""

import argparse
from datetime import datetime, timezone
from functools import partial
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
from memory import (
    BENCH_QUERY, FILES, HERE, LIMIT, REPO, RESPONSE_TIMEOUT, STREAM_LIMIT, WORKERS,
    Server, build, digest, equivalent, make_fixture, replace_once, run_fixture,
)
from run import ServerExit

BASELINE = REPO / "docs/benchmarks/phase4.1-data/measurements.json"
PACKING_STAGES = (
    "dictionary_populated", "build_table_released", "words_packed", "df_packed",
    "lookup_ready", "body_packed", "metadata_packed",
)
VARIANTS = ("baseline", "sorted", "retained-hash", "narrow-offsets", "untrimmed")


def instrument_packing(path):
    def mark(stage):
        return f'        crate::phase41::mark("{stage}");'

    finish = "        let dictionary = dictionary.finish();"
    replace_once(path, finish,
                 f'{mark("dictionary_populated")}\n{finish}\n{mark("lookup_ready")}')
    for line, stage in (
        ("        drop(ids);", "build_table_released"),
        ("        words.starts.shrink_to_fit();", "words_packed"),
        ("        document_frequency.shrink_to_fit();", "df_packed"),
        ("        counts.shrink_to_fit();", "body_packed"),
        ("        sources.shrink_to_fit();", "metadata_packed"),
    ):
        replace_once(path, line, f"{line}\n{mark(stage)}")


def prepare_variant(variant, work):
    """Produce experimental variants in disposable copies of the adopted source."""
    if variant == "retained-hash":
        report = work / "memory-index.rs"
        report.write_text((HERE / report.name).read_text().replace(
            '("sorted_ids", vector(&self.dictionary.sorted_ids)),',
            '("hash_table", (self.dictionary.ids.len() * size_of::<u32>(), '
            'self.dictionary.ids.allocation_size())),',
        ).replace("            0,\n            0,", """            self.dictionary.ids.capacity(),
            size_of::<u32>(),"""))

        def keep_hash(path):
            replace_once(path, "    sorted_ids: Vec<u32>,",
                         "    ids: HashTable<u32>,\n    hasher: RandomState,")
            start = path.read_text().index("        let index = self")
            end = path.read_text().index("\n    }", start)
            source = path.read_text()
            path.write_text(source[:start] + """        self.ids
            .find(self.hasher.hash_one(word), |&id| self.words.get(id) == word)
            .copied()""" + source[end:])
            replace_once(path, "            ..\n        } = self;\n        drop(ids);",
                         "            hasher,\n        } = self;")
            source = path.read_text()
            start = source.index("        // Keep insertion-order")
            end = source.index("\n    }", start)
            path.write_text(source[:start] +
                            "        Dictionary { words, ids, hasher, document_frequency }"
                            + source[end:])

        return keep_hash, report
    if variant == "narrow-offsets":
        def narrow(path):
            replace_once(path, "starts: Vec<usize>", "starts: Vec<u32>")
            replace_once(path, ".unwrap_or(self.text.len());",
                         ".map_or(self.text.len(), |end| end as usize);")
            replace_once(path, "self.text[self.starts[index]..end]",
                         "self.text[self.starts[index] as usize..end]")
            replace_once(path, "self.starts.push(self.text.len());",
                         "self.starts.push(u32::try_from(self.text.len()).unwrap());")

        return narrow, None
    if variant == "untrimmed":
        def untrim(path):
            for target in ("document_frequency", "path_counts", "counts", "documents", "sources"):
                line = "            " if target == "path_counts" else "        "
                replace_once(path, f"{line}{target}.shrink_to_fit();\n", "")
            replace_once(path, "            mut document_frequency,",
                         "            document_frequency,")
            replace_once(path, "root: &Path, mut sources:", "root: &Path, sources:")

        return untrim, None
    return None, None


def short_trials(binaries, work, root, edit, cases, references):
    reports = {}
    for name, (binary, limit) in binaries.items():
        print(f"{work.name}: {name} ({limit} MiB)", flush=True)
        completed = []
        operation = "initialize"
        cache = work / name
        server = Server(binary, root, cache, limit, RESPONSE_TIMEOUT)
        try:
            with server:
                server.initialize()
                for operation, cycle in cases[:4]:
                    if operation in ("cold", "rebuild"):
                        edit(cycle)
                    row, results = server.measure_search(None, query=BENCH_QUERY, reset_peak=True)
                    equivalent(references[cycle % len(references)]["results"], results)
                    completed.append({"kind": operation, "rebuild": cycle, **row})
        except (ServerExit, TimeoutError) as error:
            failure = {"kind": operation, "error": str(error), "stderr": server.stderr[:400]}
        else:
            failure = None
            states = [json.loads(line)["index"] for line in
                      (cache / "code-bm25-mcp/usage.ndjson").read_text().splitlines()]
            if states != ["rebuilt", "reused", "rebuilt", "rebuilt"]:
                raise ValueError(f"{name}: unexpected index states: {states}")
        reports[name] = {"address_space_mib": limit, "completed": completed, "failure": failure,
                         "exit_code": server.proc.returncode,
                         "process_peak_rss_kib": server.usage.ru_maxrss}
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--streaming", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--phase41-source", required=True, type=Path,
                        help="source snapshot with the Phase 4.1 memory-index.rs")
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--target", type=Path, default=REPO / "target/phase42/build")
    parser.add_argument("--screen", action="store_true", help="compare candidates on 1024 files")
    parser.add_argument("--files", type=int, nargs="+", choices=FILES, default=FILES)
    parser.add_argument("--rebuilds", type=int, default=20)
    parser.add_argument("--repetitions", type=int, default=2)
    args = parser.parse_args()
    if args.output.exists() or not args.streaming.is_file():
        parser.error("require new output path and existing streaming binary")
    if not 2 <= args.rebuilds <= 40 or not 1 <= args.repetitions <= 4:
        parser.error("require 2–40 rebuilds and 1–4 instrumented runs")

    phase41 = args.phase41_source.resolve()
    historical = json.loads(BASELINE.read_text())
    for name, expected in historical["source_sha256"].items():
        if digest(phase41 / name) != expected:
            parser.error(f"Phase 4.1 source fingerprint differs: {name}")
    streaming = args.streaming.resolve()
    result = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(), "libc": platform.libc_ver(),
        "cpu_model": next(line.split(": ", 1)[1] for line in
                          Path("/proc/cpuinfo").read_text().splitlines()
                          if line.startswith("model name")),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "rust": subprocess.check_output(["rustc", "-Vv"], text=True),
        "scratch_filesystem": subprocess.check_output(
            ["stat", "-f", "-c", "%T", args.scratch], text=True).strip(),
        "query": BENCH_QUERY, "streaming_sha256": digest(streaming),
        "runner_sha256": {name: digest(HERE / name)
                          for name in ("vocabulary.py", "memory.py", "memory.rs", "memory-index.rs")},
        "limits": {"address_space_mib": LIMIT, "comparison_address_space_mib": STREAM_LIMIT,
                   "timeout_seconds_per_response": RESPONSE_TIMEOUT, "tokio_workers": WORKERS},
        "variants": {},
    }
    with tempfile.TemporaryDirectory(prefix="bm25-phase42-", dir=args.scratch) as temporary:
        work = Path(temporary)
        for variant in VARIANTS if args.screen else ("baseline", "sorted"):
            print(variant, flush=True)
            workspace = work / variant
            workspace.mkdir()
            source_root = phase41 if variant == "baseline" else REPO
            prepare, report = prepare_variant(variant, workspace)
            if variant == "baseline":
                report = phase41 / "memory-index.rs"
            stages = PACKING_STAGES if variant == "sorted" else ()
            plain, measured, fingerprints = build(
                workspace, args.target.resolve(), source_root=source_root, index_report=report,
                prepare=prepare, instrument=instrument_packing if stages else None)
            inputs = []
            result["variants"][variant] = {
                "source_sha256": fingerprints,
                "binaries_sha256": {binary.name: digest(binary) for binary in (plain, measured)},
                "inputs": inputs,
            }
            if variant == "baseline":
                baseline_binary = plain
                if not args.screen:
                    continue
            if args.screen:
                fixtures = [(1024, "standard", make_fixture),
                            (1024, "repeated", partial(make_fixture, vocabulary_period=8))]
                rebuilds, repetitions = 2, 1
            else:
                fixtures = [(size, "standard", make_fixture) for size in args.files]
                rebuilds, repetitions = args.rebuilds, args.repetitions
            for size, name, make_input in fixtures:
                fixture_work = workspace / f"{size}-{name}"
                fixture_work.mkdir()
                checks = None if args.screen else partial(
                    short_trials, {"phase41_repeat": (baseline_binary, LIMIT),
                                   "phase41_limit": (baseline_binary, STREAM_LIMIT),
                                   "phase42_limit": (plain, STREAM_LIMIT)})
                measurement = run_fixture(
                    fixture_work, size, plain, measured, streaming, rebuilds, repetitions,
                    make_input=make_input, extra_trials=checks, variant_stages=stages)
                inputs.append({"vocabulary": name, **measurement})
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, separators=(",", ":"))
        output.write("\n")


if __name__ == "__main__":
    main()
