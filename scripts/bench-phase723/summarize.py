#!/usr/bin/env python3
"""Summarize the per-request JSON from the Phase 7.2.3 performance suite."""

import argparse
import csv
import json
import math
import statistics
from pathlib import Path


def median(rows, key):
    return round(statistics.median(row[key] for row in rows), 3)


def summarize(folder):
    for path in sorted(folder.glob("phase6-*.json")):
        dataset = json.loads(path.read_text())
        for mode in ("stock", "memory", "disk"):
            requests = [request for run in dataset["runs"] if run["mode"] == mode
                        for request in run["requests"]]
            for kind in ("initial", "reuse", "edit", "burst"):
                rows = [request for request in requests if request["kind"] == kind]
                if not rows:
                    continue
                duration = sorted(row["wall_ms"] for row in rows)
                stages = [row["stages"] for row in rows if "stages" in row]
                pss = [row["smaps_kib"]["Pss"] for row in rows]
                yield {
                    "fixture_files": dataset["fixture"]["files"], "mode": mode,
                    "request": kind, "n": len(rows),
                    "wall_p50_ms": median(rows, "wall_ms"),
                    "wall_p95_ms": duration[math.ceil(len(duration) * 0.95) - 1],
                    "wall_max_ms": duration[-1],
                    "cpu_p50_ms": median(rows, "cpu_ms"),
                    "rss_peak_max_mib": round(max(row["peak_rss_kib"] for row in rows) / 1024, 3),
                    "pss_p50_mib": round(statistics.median(pss) / 1024, 3),
                    "pss_max_mib": round(max(pss) / 1024, 3),
                    "rchar_p50_bytes": median(rows, "rchar"),
                    "wchar_p50_bytes": median(rows, "wchar"),
                    "read_p50_bytes": median(rows, "read_bytes"),
                    "write_p50_bytes": median(rows, "write_bytes"),
                    "journal_sample_peak_bytes": max(row["journal_sample_peak_bytes"] or 0 for row in rows)
                    if mode == "disk" else None,
                    **{key + "_p50": median(stages, key) if stages else None for key in (
                        "retokenized", "snapshot_us", "update_us", "read_tokenize_encode_us",
                        "score_us", "snippet_us", "commit_us")},
                }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    args = parser.parse_args()
    rows = list(summarize(args.dataset))
    if not rows:
        parser.error("no Phase 6 fixture data")
    with (args.dataset / "requests.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, rows[0])
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
