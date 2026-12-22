#!/usr/bin/env python3
"""Write request, stage and live-index comparisons from Phase 7.2.2 raw JSON."""

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

MIB = 1024 * 1024


def p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def rounded(value):
    return round(value, 6)


def write_rows(path, rows):
    with path.open("x", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def collect(path):
    requests, stages, indexes = [], [], []
    for raw in sorted(path.glob("*.json")):
        data = json.loads(raw.read_text())
        if "fixture" not in data or "runs" not in data:
            continue
        groups = defaultdict(list)
        for run in data["runs"]:
            for row in run["requests"]:
                groups[run["mode"], row["kind"]].append(row)
        for (mode, kind), rows in groups.items():
            wall = [row["wall_ms"] for row in rows]
            requests.append({
                "fixture": raw.stem, "mode": mode, "request": kind, "n": len(rows),
                "wall_p50_ms": rounded(median(wall)), "wall_p95_ms": p95(wall), "wall_max_ms": max(wall),
                "cpu_p50_ms": rounded(median(row["cpu_ms"] for row in rows)),
                "rss_peak_max_mib": rounded(max(row["peak_rss_kib"] for row in rows) / 1024),
                "pss_p50_mib": rounded(median(row["smaps_kib"]["Pss"] for row in rows) / 1024),
                "rchar_p50_bytes": median(row["rchar"] for row in rows),
                "read_bytes_p50": median(row["read_bytes"] for row in rows),
            })
            if mode == "stock":
                continue
            names = rows[0]["trace"]["stages"]
            for stage in names:
                samples = [row["trace"]["stages"][stage] for row in rows]
                record = {
                    "fixture": raw.stem, "mode": mode, "request": kind, "stage": stage, "n": len(samples),
                    "calls_p50": median(sample["calls"] for sample in samples),
                    "time_p50_ms": rounded(median(sample["ns"] for sample in samples) / 1e6),
                    "time_p95_ms": rounded(p95([sample["ns"] for sample in samples]) / 1e6),
                }
                for key in ("peak_live", "peak_growth", "peak_above_endpoints"):
                    record[f"{key}_max_mib"] = (
                        rounded(max(sample[f"{key}_bytes"] for sample in samples) / MIB) if mode == "heap" else ""
                    )
                for key in ("allocation_growth", "allocation_free"):
                    record[f"{key}_p50_mib"] = (
                        rounded(median(sample[f"{key}_bytes"] for sample in samples) / MIB) if mode == "heap" else ""
                    )
                stages.append(record)
            if mode == "heap" and rows[0]["trace"]["index"]:
                for name in rows[0]["trace"]["index"]:
                    values = [row["trace"]["index"][name] for row in rows]
                    indexes.append({
                        "fixture": raw.stem, "request": kind, "component": name, "n": len(values),
                        "used_p50_mib": rounded(median(value["used_bytes"] for value in values) / MIB),
                        "capacity_p50_mib": rounded(median(value["capacity_bytes"] for value in values) / MIB),
                    })
    return requests, stages, indexes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="directory produced by run.py")
    parser.add_argument("--output", type=Path, help="defaults to the data directory")
    args = parser.parse_args()
    output = args.output or args.data
    output.mkdir(parents=True, exist_ok=True)
    for name, rows in zip(("requests", "stages", "indexes"), collect(args.data), strict=True):
        if rows:
            write_rows(output / f"{name}.csv", rows)


if __name__ == "__main__":
    main()
