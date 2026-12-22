"""Replay the Phase 6 quality and MCP recovery checks on the measured binaries."""

import hashlib
import json

import evaluate
from stress import verify_mcp_failure_and_recovery


def verify(work, output, binaries):
    from run import REPO

    previous = json.loads((REPO / "docs/benchmarks/phase6-data/quality.json").read_text())
    qrel_bytes = (evaluate.HERE / "qrels.json").read_bytes()
    qrels = json.loads(qrel_bytes)
    qrel_hash = hashlib.sha256(qrel_bytes).hexdigest()
    if qrel_hash != previous["qrels_sha256"]:
        raise ValueError("Phase 6 qrels changed")
    # Probe reports the frozen implementation's full internal state. The MCP
    # executables themselves are the same binaries used for measurement.
    _, probe = evaluate.build(work / "phase2-probe", None, source_root=work / "source-before")
    groups = {}
    reference = None
    for mode, binary in binaries.items():
        root = work / f"quality-{mode}"
        root.mkdir()
        records, quality, corpus, checks = evaluate.collect(root, (binary, probe), qrels)
        checks.equal("Phase 6 corpora", previous["corpus_sha256"], corpus)
        checks.equal("Phase 6 quality", previous["quality"]["candidate"], quality)
        if reference is None:
            reference = (records, quality, corpus)
        equivalent = evaluate.compare(reference[0], records)
        equivalent.equal("corpus fingerprints", reference[2], corpus)
        equivalent.equal("all quality metrics", reference[1], quality)
        recovery = work / f"recovery-{mode}"
        recovery.mkdir()
        groups[mode] = {"checks": vars(checks), "equivalence_with_stock": vars(equivalent),
                        "failure_recovery": verify_mcp_failure_and_recovery(binary, recovery)}
    report = {"qrels_sha256": qrel_hash, "corpus_sha256": reference[2],
              "probe_sha256": hashlib.sha256(probe.read_bytes()).hexdigest(),
              "score_tolerance": evaluate.SCORE_TOLERANCE, "modes": groups}
    with (output / "quality.json").open("x") as file:
        json.dump(report, file, indent=2, ensure_ascii=False)
        file.write("\n")
    for mode, group in groups.items():
        if group["checks"]["failures"] or group["equivalence_with_stock"]["failures"]:
            raise ValueError(f"{mode}: Phase 6 quality mismatch")
        print(f"quality/{mode}: {group['equivalence_with_stock']['count']} equivalence checks passed", flush=True)
