#!/usr/bin/env python3
"""Compare search equivalence and measure ranked retrieval on fixed corpora."""

import argparse
import fcntl
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
from fixtures import (LIFECYCLE_QUERIES, LIFECYCLE_STAGES, SYNTHETIC_CASES,
                      expected_lifecycle, synthetic, transition)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "bench-phase1"))
from run import MIB, REPO, RUNTIME_ENV, Server, export_revision, git

BASELINE_REVISION = "c7054cea6657895475a3d84a4e30e986f67afc44"
KS = (1, 3, 8, 50)
DEFAULT_K = 8
LIMIT_MIB = 2048
TIMEOUT = 60
SCORE_TOLERANCE = 1e-12


def build(work, revision, *, source_root=REPO):
    work.mkdir()
    source = work / "source"
    if revision:
        export_revision(revision, source)
    else:
        shutil.copytree(source_root / "src", source / "src")
        for name in ("Cargo.toml", "Cargo.lock"):
            shutil.copy2(source_root / name, source)
    bin_dir = source / "src/bin"
    bin_dir.mkdir(exist_ok=True)
    probe = bin_dir / "phase2-probe.rs"
    compact = source / "src/search/compact.rs"
    if compact.is_file():
        # Compile the diagnostic view of the candidate's actual index only in
        # the isolated evaluation tree. The production executable omits it.
        search = source / "src/search.rs"
        compact.with_name("compact-diagnostics.rs").write_bytes(
            (HERE / "compact-diagnostics.rs").read_bytes())
        with compact.open("a", encoding="utf-8") as module:
            module.write('''
#[allow(dead_code)]
mod diagnostics {
    use super::*;
    include!("compact-diagnostics.rs");
}
#[allow(unused_imports)]
pub(crate) use diagnostics::inspect;
''')
        with search.open("a", encoding="utf-8") as module:
            module.write("\n#[allow(unused_imports)]\npub(crate) use compact::inspect;\n")
        driver = (HERE.parent / "bench-phase3/probe.rs").read_text(encoding="utf-8")
        probe.write_text(driver.replace("../phase3/mod.rs", "../search.rs"), encoding="utf-8")
    else:
        shutil.copy2(HERE / "probe.rs", probe)
    target = REPO / "target/eval-phase2"
    binaries = [work / name for name in ("code-bm25-mcp", "phase2-probe")]
    target.mkdir(parents=True, exist_ok=True)
    with (target / "phase2-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Archives can have older mtimes than another revision's Cargo fingerprints.
        # Reuse dependencies, but always rebuild the evaluated package.
        subprocess.run(
            ["cargo", "clean", "--release", "--package", "code-bm25-mcp", "--target-dir", target],
            cwd=source, check=True,
        )
        subprocess.run(
            ["cargo", "build", "--locked", "--release", "--target-dir", target,
             "--bin", "code-bm25-mcp", "--bin", "phase2-probe"], cwd=source, check=True,
        )
        for binary in binaries:
            shutil.copy2(target / "release" / binary.name, binary)
    return binaries


def make_roots(work):
    project, generated = work / "project", work / "synthetic"
    export_revision(BASELINE_REVISION, project)
    synthetic(generated)
    roots = {"project": project, "synthetic": generated}
    for root in roots.values():
        git("init", "-q", "--template=", cwd=root)
        git("add", "--all", cwd=root)
    return roots


def fingerprint(root):
    digest = hashlib.sha256()
    paths = sorted(path for path in root.rglob("*")
                   if path.is_file() and path.relative_to(root).parts[0] != ".git")
    for path in paths:
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def inspect(probe, root, cache, query, scope, stats):
    limit = LIMIT_MIB * MIB
    result = subprocess.run(
        ["prlimit", f"--as={limit}:{limit}", "--core=0:0", "--", probe],
        cwd=root, env={**RUNTIME_ENV, "XDG_CACHE_HOME": str(cache)},
        input=json.dumps({"query": query, "path": scope, "stats": stats}),
        text=True, encoding="utf-8", capture_output=True, timeout=TIMEOUT, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{probe} exited {result.returncode}: {result.stderr[-1000:]}")
    return json.loads(result.stdout)


def mcp_search(server, query, scope, k):
    args = {"query": query}
    if scope is not None:
        args["path"] = scope
    if k is not None:
        args["top_k"] = k
    response = server.send("tools/call", {"name": "search_code", "arguments": args})
    if response.get("isError"):
        raise ValueError(f"search failed: {str(response)[:500]}")
    return json.loads(response["content"][0]["text"])


def validate_api(server, checks, label):
    for extra, message in [
        ({"query": ""}, "query must not be empty"),
        ({"top_k": 0}, "top_k must be 1..=50"),
        ({"top_k": 51}, "top_k must be 1..=50"),
        ({"path": ""}, "invalid path"),
        ({"path": "../src"}, "invalid path"),
        ({"path": "/src"}, "invalid path"),
    ]:
        try:
            mcp_search(server, extra.get("query", "token"), extra.get("path"), extra.get("top_k"))
        except ValueError as error:
            checks.equal(f"{label}/invalid/{extra}", True, message in str(error))
        else:
            checks.equal(f"{label}/invalid/{extra}", True, False)


def first_difference(expected, actual, field="$"):
    if type(expected) is not type(actual):
        return f"{field}: {type(expected).__name__} != {type(actual).__name__}"
    if isinstance(expected, dict):
        if expected.keys() != actual.keys():
            missing = sorted(expected.keys() - actual.keys())[:4]
            extra = sorted(actual.keys() - expected.keys())[:4]
            return f"{field}: missing keys {missing!r}, extra keys {extra!r}"
        pairs = ((f"{field}.{key}", value, actual[key]) for key, value in expected.items())
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{field}: length {len(expected)} != {len(actual)}"
        pairs = ((f"{field}[{i}]", left, right)
                 for i, (left, right) in enumerate(zip(expected, actual)))
    elif isinstance(expected, float):
        if not (math.isfinite(expected) and math.isfinite(actual)
                and math.isclose(expected, actual, rel_tol=SCORE_TOLERANCE,
                                 abs_tol=SCORE_TOLERANCE)):
            return f"{field}: {expected!r} != {actual!r}"
        return None
    else:
        if expected != actual:
            return f"{field}: {repr(expected)[:100]} != {repr(actual)[:100]}"
        return None
    for child, left, right in pairs:
        difference = first_difference(left, right, child)
        if difference:
            return difference
    return None


class Checks:
    def __init__(self):
        self.count = 0
        self.failures = []

    def equal(self, label, expected, actual):
        self.count += 1
        difference = first_difference(expected, actual)
        if difference:
            self.failures.append(f"{label}: {difference}")


def reference_scores(stats, tokens, scope):
    """Recompute scores by scanning every document's observed term counts."""
    scores = []
    n = stats["document_count"]
    for doc in stats["documents"]:
        path = doc["path"]
        if scope is not None and path != scope and not path.startswith(scope + "/"):
            continue
        score = 0.0
        for token in tokens:
            tf = doc["body_tf"].get(token, 0) + 3 * doc["path_tf"].get(token, 0)
            if tf:
                df = stats["document_frequency"][token]
                idf = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
                norm = 1.2 * (1.0 - 0.75 + 0.75 * doc["length"] / stats["average_length"])
                score += idf * tf * 2.2 / (tf + norm)
        if score > 0:
            scores.append([path, doc["line"], score])
    return sorted(scores, key=lambda result: -result[2])


def evaluate_queries(server, probe, root, cache, label, cases, checks):
    observed = {}
    stats = None
    for name, (query, scope, k) in cases.items():
        view = inspect(probe, root, cache, query, scope, stats is None)
        if stats is None:
            stats = view.pop("stats")
        results = mcp_search(server, query, scope, k)
        candidates = view["results"]
        case = f"{label}/{name}"
        checks.equal(case + "/mcp_vs_all", candidates[:DEFAULT_K if k is None else k], results)
        checks.equal(case + "/bm25_scan", reference_scores(stats, view["query_tokens"], scope),
                     [[r["path"], r["line"], r["score"]] for r in candidates])
        observed[name] = {"mcp": results, **view}
    return {"stats": stats, "queries": observed}


def resolve_anchors(root, qrels):
    anchors = []
    for path, text in qrels["relevant"]:
        source = (root / path).read_text(encoding="utf-8")
        hits = [i for i, line in enumerate(source.split("\n"), 1) if text in line]
        if len(hits) != 1:
            raise ValueError(f"anchor {path} {text!r} occurs on {len(hits)} lines")
        scope = qrels.get("path")
        if scope is not None and path != scope and not path.startswith(scope + "/"):
            raise ValueError(f"anchor {path} outside scope {scope}")
        anchors.append((path, hits[0], text))
    if len({(path, line) for path, line, _ in anchors}) != len(anchors):
        raise ValueError("duplicate gold locations")
    return anchors


def quality(root, data, assessments):
    docs = {(doc["path"], doc["line"]): doc["end_line"] for doc in data["stats"]["documents"]}
    cases = {}
    for name, qrels in assessments.items():
        anchors = resolve_anchors(root, qrels)
        gold_paths = {p for p, _, _ in anchors}
        results = data["queries"]["qrel/" + name]["mcp"]
        if not anchors:
            cases[name] = {"false_positive": bool(results), "returned": len(results)}
            continue
        matched = []
        visible_at_8 = set()
        for rank, hit in enumerate(results, 1):
            path, start = hit["path"], hit["line"]
            end = docs[path, start]
            located = {(p, line) for p, line, _ in anchors if path == p and start <= line <= end}
            matched.append(located)
            if rank <= 8:
                snippet_lines = hit["snippet"].split("\n")
                snippet_start = hit.get("snippet_line", start)
                visible_at_8.update((p, line) for p, line, text in anchors
                                    if (p, line) in located
                                    and 0 <= line - snippet_start < len(snippet_lines)
                                    and text in snippet_lines[line - snippet_start])
        first_location = next((i for i, found in enumerate(matched, 1) if found), None)
        first_file = next((i for i, r in enumerate(results, 1) if r["path"] in gold_paths), None)
        metrics = {
            "location_mrr@50": 1 / first_location if first_location else 0.0,
            "file_mrr@50": 1 / first_file if first_file else 0.0,
        }
        for k in KS:
            locations = set().union(*matched[:k])
            files = {r["path"] for r in results[:k]} & gold_paths
            metrics.update({
                f"location_recall@{k}": len(locations) / len(anchors),
                f"chunk_precision@{k}": sum(bool(found) for found in matched[:k]) / k,
                f"file_recall@{k}": len(files) / len(gold_paths),
                f"file_precision@{k}": len(files) / k,
            })
        cases[name] = {
            "metrics": metrics, "gold_locations": len(anchors), "returned": len(results),
            "first_location_rank": first_location, "first_file_rank": first_file,
            "visible_locations@8": len(visible_at_8),
            "first_result": [results[0]["path"], results[0]["line"]] if results else None,
        }
    positive = [case["metrics"] for case in cases.values() if "metrics" in case]
    return {
        "answerable_cases": len(positive),
        "no_answer_cases": len(cases) - len(positive),
        "no_answer_false_positives": sum(case.get("false_positive", False) for case in cases.values()),
        "macro": {key: sum(m[key] for m in positive) / len(positive) for key in positive[0]},
        "cases": cases,
    }


def lifecycle(server, probe, root, cache, stage, checks):
    cases = {name: (query, scope, 50) for name, (query, scope) in LIFECYCLE_QUERIES.items()}
    data = evaluate_queries(server, probe, root, cache, "lifecycle/" + stage, cases, checks)
    for name, path in expected_lifecycle(stage).items():
        expected = [[path, 1, (root / path).read_text(encoding="utf-8").rstrip("\n")]] if path else []
        actual = [[r["path"], r["line"], r["snippet"]] for r in data["queries"][name]["mcp"]]
        checks.equal(f"lifecycle/{stage}/{name}/expected", expected, actual)
    return data


def collect(work, binaries, qrels):
    binary, probe = binaries
    records, measurements, fingerprints = {}, {}, {}
    checks = Checks()
    for corpus, root in make_roots(work).items():
        fingerprints[corpus] = fingerprint(root)
        cases = dict(SYNTHETIC_CASES) if corpus == "synthetic" else {}
        cases.update({"qrel/" + name: (q["query"], q.get("path"), 50)
                      for name, q in qrels[corpus].items()})
        cache = work / (corpus + "-mcp-cache")
        with Server(binary, root, cache, LIMIT_MIB, TIMEOUT) as server:
            server.initialize()
            data = evaluate_queries(server, probe, root, work / (corpus + "-probe"), corpus, cases, checks)
            records[corpus] = data
            measurements[corpus] = quality(root, data, qrels[corpus])
            if corpus == "synthetic":
                validate_api(server, checks, corpus)
                for stage in LIFECYCLE_STAGES[:-1]:
                    transition(root, stage, git)
                    records[stage] = lifecycle(server, probe, root, work / (stage + "-probe"), stage, checks)
        if corpus == "synthetic":
            with Server(binary, root, cache, LIMIT_MIB, TIMEOUT) as server:
                server.initialize()
                records["restart"] = lifecycle(server, probe, root, work / "restart-probe", "restart", checks)
    return records, measurements, fingerprints, checks


def compare(baseline, candidate):
    checks = Checks()
    for stage, expected in baseline.items():
        checks.equal(stage + "/index_statistics", expected["stats"], candidate[stage]["stats"])
        for name, query in expected["queries"].items():
            for field, value in query.items():
                checks.equal(f"{stage}/{name}/{field}", value, candidate[stage]["queries"][name][field])
    return checks


def quality_regressions(baseline, candidate, qrels):
    gates = ("location_recall@8", "file_recall@8", "location_mrr@50", "file_mrr@50")
    regressions = []
    for corpus, assessments in qrels.items():
        for metric in gates:
            if candidate[corpus]["macro"][metric] < baseline[corpus]["macro"][metric]:
                regressions.append(f"{corpus}/macro/{metric}")
        for name, qrel in assessments.items():
            if not qrel.get("critical"):
                continue
            old = baseline[corpus]["cases"][name]
            new = candidate[corpus]["cases"][name]
            if "metrics" in old:
                regressions.extend(f"{corpus}/{name}/{metric}" for metric in gates
                                   if new["metrics"][metric] < old["metrics"][metric])
            elif new["false_positive"] and not old["false_positive"]:
                regressions.append(f"{corpus}/{name}/false_positive")
    return regressions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new JSON report path")
    parser.add_argument("--phase5-baseline", type=Path,
                        help="compare against verified Phase 5 sources, keeping Phase 2 corpora")
    candidate = parser.add_mutually_exclusive_group()
    candidate.add_argument("--revision", help="candidate git revision (default: working tree)")
    candidate.add_argument("--binary", type=Path, help="prebuilt candidate MCP executable")
    parser.add_argument("--probe", type=Path, help="candidate diagnostic executable for --binary")
    args = parser.parse_args()
    if bool(args.binary) != bool(args.probe):
        parser.error("--binary and --probe must be given together")
    if args.output.exists():
        parser.error("--output must be a new report path")
    revision = git("rev-parse", "--verify", args.revision + "^{commit}").decode().strip() if args.revision else None
    qrel_bytes = (HERE / "qrels.json").read_bytes()
    qrels = json.loads(qrel_bytes)
    if args.phase5_baseline:
        reports = REPO / "docs/benchmarks/phase5-data"
        previous = json.loads((reports / "quality.json").read_bytes())
        hashes = json.loads((reports / "performance.json").read_bytes())["source_sha256"]["candidate"]
        for name, expected in hashes.items():
            if hashlib.sha256((args.phase5_baseline / name).read_bytes()).hexdigest() != expected:
                parser.error(f"Phase 5 baseline hash mismatch: {name}")

    with tempfile.TemporaryDirectory(prefix="code-bm25-phase2-") as temp:
        work = Path(temp)
        baseline_build = work / "baseline"
        baseline_binaries = (build(baseline_build, None, source_root=args.phase5_baseline)
                             if args.phase5_baseline else build(baseline_build, BASELINE_REVISION))
        candidate_build = work / "candidate"
        candidate_binaries = ([args.binary.resolve(), args.probe.resolve()] if args.binary
                              else build(candidate_build, revision))
        base, base_quality, base_inputs, base_checks = collect(baseline_build, baseline_binaries, qrels)
        candidate_build.mkdir(exist_ok=True)
        new, new_quality, new_inputs, new_checks = collect(candidate_build, candidate_binaries, qrels)
        equivalence = compare(base, new)
        equivalence.equal("corpus fingerprints", base_inputs, new_inputs)
        if args.phase5_baseline:
            base_checks.equal("Phase 5 corpora", previous["corpus_sha256"], base_inputs)
            base_checks.equal("Phase 5 qrels", previous["qrels_sha256"], hashlib.sha256(qrel_bytes).hexdigest())
            base_checks.equal("Phase 5 quality", previous["modes"]["combined"]["quality"], base_quality)
            equivalence.equal("all quality metrics", base_quality, new_quality)
        regressions = quality_regressions(base_quality, new_quality, qrels)
        report = {
            "baseline_revision": "Phase 5" if args.phase5_baseline else BASELINE_REVISION,
            "candidate": revision or (str(candidate_binaries[0]) if args.binary else "working tree"),
            "candidate_binary_sha256": hashlib.sha256(candidate_binaries[0].read_bytes()).hexdigest(),
            "candidate_probe_sha256": hashlib.sha256(candidate_binaries[1].read_bytes()).hexdigest(),
            "corpus_sha256": base_inputs,
            "qrels_sha256": hashlib.sha256(qrel_bytes).hexdigest(),
            "score_tolerance": SCORE_TOLERANCE,
            "checks": {name: vars(group) for name, group in
                       (("baseline", base_checks), ("candidate", new_checks), ("equivalence", equivalence))},
            "coverage": {stage: {
                "documents": data["stats"]["document_count"],
                "terms": len(data["stats"]["document_frequency"]),
                "average_length": data["stats"]["average_length"],
                "positive_candidates": {name: len(q["results"]) for name, q in data["queries"].items()},
            } for stage, data in base.items()},
            "quality_regressions": regressions,
            "quality": {"baseline": base_quality, "candidate": new_quality},
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    for name, group in report["checks"].items():
        print(f"{name}: {group['count']} checks, {len(group['failures'])} failed")
        for failure in group["failures"][:5]:
            print(f"  {failure}")
    print(f"quality regressions: {len(regressions)}; report: {args.output}")
    return int(bool(base_checks.failures or new_checks.failures or equivalence.failures or regressions))


if __name__ == "__main__":
    sys.exit(main())
