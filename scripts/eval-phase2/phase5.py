#!/usr/bin/env python3
"""Evaluate Phase 5 against the archived Phase 4.2 source and fixed Phase 2 qrels."""

import argparse
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile

from evaluate import HERE, REPO, SCORE_TOLERANCE, Checks, build, collect, compare, quality_regressions


REPORTS = REPO / "docs/benchmarks"
MODES = ("paths", "tokens", "snippets", "combined")


def read_json(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_baseline(root):
    expected = read_json(REPORTS / "phase4.2-data/measurements.json")
    expected = expected["variants"]["sorted"]["source_sha256"]
    for name, sha in expected.items():
        if digest(root / name) != sha:
            raise ValueError(f"Phase 4.2 baseline hash mismatch: {name}")
    return expected


def section(source, start, end):
    first = source.index(start)
    return source[first:source.index(end, first + len(start))]


def variant(root, baseline, feature):
    shutil.copytree(baseline, root)
    path = root / "src/search.rs"
    source = path.read_text()
    candidate = (REPO / "src/search.rs").read_text()
    sections = {
        "paths": [("fn files(", "struct CorpusStats {")],
        "tokens": [("fn tokenize(", "fn files(")],
        "snippets": [("pub struct SearchResult", "fn tokenize("),
                     ("struct Ranking {", "fn cache_root(")],
    }
    for start, end in sections[feature]:
        source = source.replace(section(source, start, end), section(candidate, start, end))
    if feature == "snippets":
        source = "use std::collections::HashSet;\n\n" + source
        split = "is_word_separator(c)"
        words = section(candidate, "fn words(", "fn is_word_separator(")
        if split not in words:
            raise ValueError("cannot restore legacy splitter")
        words = words.replace(split, "matches!(c, '/' | '.' | '-' | '_')")
        source = source.replace("fn files(", words + "fn files(", 1)
        compact = root / "src/search/compact.rs"
        compact.write_text(compact.read_text().replace(
            "ranking.results(root, &self.sources)", "ranking.results(root, &self.sources, terms)"))
    path.write_text(source)


def without_snippets(records):
    for data in records.values():
        for query in data["queries"].values():
            for field in ("results", "mcp"):
                for hit in query[field]:
                    hit.pop("snippet")
                    hit.pop("snippet_line", None)
    return records


def document_content(data):
    return {(doc["path"], doc["line"]): doc for doc in data["stats"]["documents"]}


def check_changes(before, after, mode, checks):
    changes = {}
    for stage, old in before.items():
        new = after[stage]
        old_docs, new_docs = document_content(old), document_content(new)
        old_paths = set(old["stats"]["manifest"])
        new_paths = set(new["stats"]["manifest"])
        checks.equal(f"{stage}/missing_paths", [], sorted(old_paths - new_paths))
        checks.equal(f"{stage}/missing_chunks", [], sorted(old_docs.keys() - new_docs.keys()))
        for key, doc in old_docs.items():
            other = new_docs.get(key, {})
            checks.equal(f"{stage}/{key}/end_line", doc["end_line"], other.get("end_line"))
            if mode == "paths":
                checks.equal(f"{stage}/{key}/counts", doc, other)
        if mode == "tokens":
            checks.equal(f"{stage}/extra_paths", [], sorted(new_paths - old_paths))
        queries = {}
        for name, expected in old["queries"].items():
            actual = new["queries"][name]
            old_rank = [(r["path"], r["line"]) for r in expected["results"]]
            new_rank = [(r["path"], r["line"]) for r in actual["results"]]
            excerpts = {(r["path"], r["line"]): (r["snippet"], r.get("snippet_line"))
                        for r in expected["results"]}
            scores = {(r["path"], r["line"]): r["score"] for r in expected["results"]}
            changed = {
                "tokens": expected["query_tokens"] != actual["query_tokens"],
                "rank_or_candidates": old_rank != new_rank,
                "common_scores": sum(
                    not math.isclose(score, r["score"], rel_tol=SCORE_TOLERANCE, abs_tol=SCORE_TOLERANCE)
                    for r in actual["results"] if (score := scores.get((r["path"], r["line"]))) is not None),
                "common_snippets": sum(
                    pair != (r["snippet"], r.get("snippet_line")) for r in actual["results"]
                    if (pair := excerpts.get((r["path"], r["line"]))) is not None),
            }
            if any(changed.values()):
                queries[name] = changed
        changes[stage] = {"new_paths": sorted(new_paths - old_paths), "queries": queries}
    if mode == "snippets":
        equivalent = compare(without_snippets(deepcopy(before)), without_snippets(deepcopy(after)))
        checks.count += equivalent.count
        checks.failures.extend(equivalent.failures)
    return changes


def check_targets(before, after, mode, checks):
    synthetic = after["synthetic"]["cases"]
    if mode in ("paths", "combined"):
        checks.equal("unicode_filename/rank", 1, synthetic["unicode_filename"]["first_location_rank"])
    if mode in ("tokens", "combined"):
        checks.equal("punctuation_identifier/rank", 1,
                     synthetic["punctuation_identifier"]["first_location_rank"])
    if mode in ("snippets", "combined"):
        checks.equal("long_line_tail/visible", 1, synthetic["long_line_tail"]["visible_locations@8"])
        checks.equal("scope_filter/visible", 1, after["project"]["cases"]["scope_filter"]["visible_locations@8"])
        for corpus, results in after.items():
            for name, case in results["cases"].items():
                old = before[corpus]["cases"][name]
                if "visible_locations@8" in old:
                    checks.equal(f"{corpus}/{name}/visible_non_regression", True,
                                 case["visible_locations@8"] >= old["visible_locations@8"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("--output must be a new path")
    baseline = args.baseline.resolve()
    previous = read_json(REPORTS / "phase4.2-data/quality.json")
    qrel_path = HERE / "qrels.json"
    qrels = read_json(qrel_path)
    qrel_sha = digest(qrel_path)
    if qrel_sha != previous["qrels_sha256"]:
        raise ValueError("Phase 2 qrels hash mismatch")
    report = {"baseline_source_sha256": verify_baseline(baseline), "qrels_sha256": qrel_sha,
              "candidate_source_sha256": {str(p.relative_to(REPO)): digest(p)
                                         for p in sorted((REPO / "src").rglob("*.rs"))}, "modes": {}}
    failed = False
    with tempfile.TemporaryDirectory(prefix="code-bm25-phase5-") as temp:
        work = Path(temp)
        for mode in ("baseline", *args.modes):
            source = baseline if mode == "baseline" else REPO
            if mode in ("paths", "tokens", "snippets"):
                source = work / f"{mode}-source"
                variant(source, baseline, mode)
            run = work / mode
            binaries = build(run, None, source_root=source)
            records, quality, inputs, checks = collect(run, binaries, qrels)
            checks.equal("phase2/corpus_sha256", previous["corpus_sha256"], inputs)
            result = {"quality": quality, "binaries_sha256": {path.name: digest(path) for path in binaries}}
            if mode == "baseline":
                checks.equal("phase42/reproduced_quality", previous["quality"]["candidate"], quality)
                base, base_quality = records, quality
                report["corpus_sha256"] = inputs
            else:
                invariants = Checks()
                result["changes"] = check_changes(base, records, mode, invariants)
                check_targets(base_quality, quality, mode, checks)
                result["invariants"] = vars(invariants)
                result["quality_regressions"] = quality_regressions(base_quality, quality, qrels)
                failed |= bool(invariants.failures or (mode == "combined" and result["quality_regressions"]))
            result["checks"] = vars(checks)
            report["modes"][mode] = result
            failed |= bool(checks.failures)
            print(f"{mode}: {checks.count} checks, {len(checks.failures)} failed; "
                  f"invariants: {len(result.get('invariants', {}).get('failures', []))}; "
                  f"quality regressions: {result.get('quality_regressions', [])}", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
