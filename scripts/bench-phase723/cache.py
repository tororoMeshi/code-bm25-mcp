#!/usr/bin/env python3
"""Measure warm and advised-cold restarts without a system-wide cache drop."""

import argparse
import os
import tempfile
import time
from pathlib import Path

from bench import (MARKERS, MODES, db_path, fixture_data, metadata, phase722,
                   request, start)
from build import REPO, build


def evict(paths):
    started = time.monotonic()
    for path in paths:
        with path.open("rb") as file:
            # DONTNEED can leave dirty pages resident. Sync only fixture files
            # and the prototype database, then measure the actual eviction.
            os.fdatasync(file.fileno())
            os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return round(time.monotonic() - started, 3)


def measure(work, output, binaries, size):
    root, fixture, paths, _, _, _, edit = fixture_data(work, size)
    edit(MARKERS[0])
    refs, runs = {}, {}
    for mode in MODES:
        cache = work / mode
        cache.mkdir()
        trace = cache / "trace.ndjson"
        with start(binaries[mode], root, cache, mode, BM25_DIFF_TRACE=trace) as server:
            initial = request(server, mode, "initial", refs, "fixed", trace, expected_changes=size)
        index = db_path(cache)
        trials = []
        for kind in ("warm_restart", "advised_cold_restart"):
            advise_seconds = None
            if kind == "advised_cold_restart":
                source_files = [root / path for path in paths]
                advise_seconds = evict(source_files + ([index] if index else []))
            with start(binaries[mode], root, cache, mode, BM25_DIFF_TRACE=trace) as server:
                before = {
                    "input": phase722.cache_sample(root, paths),
                    "index": phase722.resident_pages([index]) if index else None,
                }
                row = request(server, mode, kind, refs, "fixed", trace,
                              expected_changes=0 if index else size)
                after = {
                    "input": phase722.cache_sample(root, paths),
                    "index": phase722.resident_pages([index]) if index else None,
                }
            if server.proc.returncode:
                raise ValueError(f"{mode}/{kind}: server exit {server.proc.returncode}")
            trials.append({"advice_seconds": advise_seconds,
                           "cache_before": before, "cache_after": after, **row})
        runs[mode] = {"initial": initial, "trials": trials}
        print(f"cache/{size}/{mode}: warm and advised-cold requests complete", flush=True)
    phase722.write_json(output / "cache.json", {"fixture": fixture, "runs": runs})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--binaries", type=Path)
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    parser.add_argument("--target", type=Path, default=REPO / "target/phase723")
    parser.add_argument("--files", type=int, choices=(128, 8192, 81920), default=81920)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="bm25-phase723-cache-", dir=args.scratch) as tmp:
        work = Path(tmp)
        if args.binaries:
            folder = args.binaries.resolve()
            stock, delta = folder / "stock", folder / "delta"
        else:
            stock, delta, _ = build(work, args.target.resolve())
        binaries = {"stock": stock, "memory": delta, "disk": delta}
        metadata(output, binaries, args)
        measure(work, output, binaries, args.files)


if __name__ == "__main__":
    main()
