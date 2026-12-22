#!/usr/bin/env python3
"""Summarize Phase 7.2.4 checkpoint JSON without dropping unsuccessful gates."""

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

MIB = 1024 ** 2


def read(path):
    return json.loads(path.read_text())


def distribution(values):
    samples = sorted(values)
    return {"n": len(samples), "p50": median(samples),
            "p95": samples[math.ceil(0.95 * len(samples)) - 1], "max": samples[-1]}


def requests(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["kind"]].append(row)
    return {kind: {
        "wall_ms": distribution(row["wall_ms"] for row in selected),
        "peak_rss_mib": max(row["peak_rss_kib"] for row in selected) / 1024,
        "pss_anon_mib": median(row["smaps_kib"]["Pss_Anon"] for row in selected) / 1024,
        "journal_sample_peak_mib": max(row["journal_sample_peak_bytes"] or 0 for row in selected) / MIB,
        "rchar_mib": median(row["rchar"] for row in selected) / MIB,
        "physical_read_mib": median(row["read_bytes"] for row in selected) / MIB,
        "physical_write_mib": median(row["write_bytes"] for row in selected) / MIB,
    } for kind, selected in groups.items()}


def profile(run):
    grouped = defaultdict(list)
    for row in run["requests"]:
        grouped[row["kind"]].append(row)
    values = {}
    for kind, rows in grouped.items():
        stages = [row["stages"] for row in rows]
        sqlite = [stage["sqlite"] for stage in stages]
        measures = {key[:-3] + "_ms": median(stage[key] for stage in stages) / 1000
                    for key in stages[0] if key.endswith("_us")}
        measures.update({key[:-3] + "_ms": median(item[key] for item in sqlite) / 1000
                         for key in sqlite[0] if key.endswith("_us")})
        measures.update({key.removesuffix("_us") + "_ms" if key.endswith("_us") else key:
                         median(item["read"][key] for item in sqlite) / (1000 if key.endswith("_us") else 1)
                         for key in sqlite[0]["read"]})
        measures.update({f"rank_pager_{key}": median(item["pager_after_rank"][key] -
                        item["pager_before_rank"][key] for item in sqlite)
                         for key in ("hits", "misses", "writes")})
        measures.update({key: median(item[key] for item in sqlite)
                         for key in ("term_cache_misses", "terms_inserted", "df_rows_updated")})
        values[kind] = measures
    return values


def latency_gates(modes):
    if not {"stock", "phase724"} <= modes.keys():
        return None
    stock, candidate = (modes[mode]["requests"] for mode in ("stock", "phase724"))
    if any(summary.get(kind, {}).get("wall_ms", {}).get("n", 0) < 2
           for summary in (stock, candidate) for kind in ("initial", "reuse", "edit")):
        return None

    def ratio(kind, percentile):
        return candidate[kind]["wall_ms"][percentile] / stock[kind]["wall_ms"][percentile]

    initial = ratio("initial", "p95")
    warm = {key: ratio("reuse", key) for key in ("p50", "p95")}
    edit = {key: ratio("edit", key) for key in ("p50", "p95")}
    return {"initial_p95_ratio": initial, "warm_ratio": warm, "edit_ratio": edit,
            "initial_p95_within_1_5": initial <= 1.5,
            "warm_within_1_25": max(warm.values()) <= 1.25,
            "edit_p50_halved_and_p95_improved": edit["p50"] <= 0.5 and edit["p95"] < 1.0}


def summarize(data):
    output = {}
    for size in (8192, 81920):
        case = {"performance": {}, "profile": {}, "idle": {}}
        expected = {}
        for mode in ("stock", "phase723", "phase724"):
            runs = [read(path) for path in sorted(data.glob(f"performance-{size}-*-{mode}.json"))]
            for run in runs:
                for row in run["requests"]:
                    if expected.setdefault(row["case"], row["result_sha256"]) != row["result_sha256"]:
                        raise ValueError(f"{size}/{mode}: result mismatch")
            if runs:
                case["performance"][mode] = {
                    "requests": requests([row for run in runs for row in run["requests"]]),
                    "disk": runs[-1]["disk"],
                }
            path = data / f"profile-{size}-{mode}.json"
            if path.exists():
                run = read(path)
                case["profile"][mode] = {
                    "stages": profile(run), "requests": requests(run["requests"]), "disk": run["disk"],
                    "cold_disk_before": run.get("cold_disk_before"),
                    "cold_source_before": run.get("cold_source_before"),
                }
            path = data / f"idle-{size}-{mode}.json"
            if path.exists():
                run = read(path)
                if "idle_seconds" in run:
                    case["idle"][mode] = {
                        "seconds": run["idle_seconds"], "smaps_kib": run["idle_smaps_kib"],
                        "disk": run["idle_disk"], "requests": requests(run["requests"]),
                    }
        case["latency_gates"] = latency_gates(case["performance"])
        output[str(size)] = case
    cgroups = {81920: data / "cgroup-81920-phase724.json",
               8192: data / "cgroup-small/cgroup-8192-phase724.json"}
    for size, path in cgroups.items():
        if path.exists():
            run = read(path)
            end = run.get("cgroup_end")
            rows = run["requests"]
            output[str(size)]["cgroup"] = {
                "requests": requests(rows), "complete": end is not None,
                "end": end, "idle": run.get("cgroup_idle"), "idle_seconds": run.get("idle_seconds"),
                "burst_count": sum(row["kind"] == "burst" for row in rows),
                "peak_within_90_percent": end["peak"] <= 0.9 * 512 * MIB if end else None,
            }
    isolated = data / "isolated-performance"
    if isolated.is_dir():
        output["81920"]["isolated_performance"] = summarize(isolated)["81920"]
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(args.data), indent=2))
