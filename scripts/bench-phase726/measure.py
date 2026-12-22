#!/usr/bin/env python3
"""Replay the Phase 7.2.5 single-client workload with the Phase 7.2.6 worker."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench-phase725"))
import compare


def db_path(cache):
    return next(cache.glob("code-bm25-mcp-sqlite-v1/*/active/index.sqlite"), None)


def search(server, backend, kind, cycle, expected, source, trace, changes):
    marker = compare.MARKERS[cycle % 2].decode()
    row, hits = server.measure_search(None, query=compare.bench.BENCH_QUERY)
    if row["result_sha256"] != expected[marker]:
        raise ValueError(f"unexpected Phase 7.2.5 result hash for {kind}/{marker}")
    if not any(hit["path"] == source[1]["changed_file"] and hit["line"] == 1
               and marker in hit["snippet"] for hit in hits):
        raise ValueError(f"updated marker missing for {kind}")
    return {**row, "case": marker, "kind": kind}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Phase 7.2.5 prepared input directory")
    parser.add_argument("--baseline", type=Path, required=True, help="Phase 7.2.5 result JSON")
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    baseline = json.loads(args.baseline.read_bytes())
    fixture = json.loads((args.input / "fixture.json").read_bytes())
    for key in ("files", "source_bytes", "fixture_sha256", "changed_file"):
        if fixture[key] != baseline["fixtures"][0][key]:
            raise ValueError(f"prepared input differs from baseline for {key}")
    refs = {}
    for step in baseline["requests"]:
        for row in step["clients"]:
            compare.bench.phase722.check_equal(refs, row["case"], row["result_sha256"])
    group, control = compare.scope()
    with tempfile.TemporaryDirectory(prefix="bm25-726-perf-") as temporary:
        work = Path(temporary)
        root = work / "tree"
        subprocess.run(["cp", "-a", "--reflink=auto", args.input / "large", root], check=True)
        binaries = work / "bin"
        binaries.mkdir()
        shutil.copy2(args.binary, binaries / "delta")
        run = SimpleNamespace(binaries=binaries, output=args.output, scratch=work, pair=None)
        label = f"phase726-{fixture['files']}-{baseline['memory_max_mib']}"
        source = root, fixture, (args.input / "original").read_bytes()
        with patch.object(compare, "case", search), patch.object(compare, "db_path", db_path):
            result = compare.run_trial(run, group, control, [source], label, "sqlite",
                                       baseline["memory_max_mib"], refs=[refs])
        with args.binary.open("rb") as f:
            result["binary_sha256"] = hashlib.file_digest(f, "sha256").hexdigest()
        result["phase725_reference"] = args.baseline.name
        compare.publish(args.output / f"{label}.json", result)
        if "error" in result or len(result["requests"]) != 9:
            raise RuntimeError(result.get("error", "benchmark did not complete all requests"))


if __name__ == "__main__":
    main()
