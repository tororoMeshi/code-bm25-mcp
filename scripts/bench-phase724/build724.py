"""Build Phase 6, the unmodified Phase 7.2.3, and the patched prototype."""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "bench-phase723"))
import bench


def build(output, target, scratch):
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="bm25-724-build-", dir=scratch) as temporary:
        work = Path(temporary)
        stock, previous, _ = bench.build(work, target)
        shutil.copy2(stock, output / "stock")
        shutil.copy2(previous, output / "previous")
        candidate = work / "candidate"
        subprocess.run(["git", "apply", str(HERE / "prototype.patch")], cwd=candidate, check=True)
        subprocess.run([
            "cargo", "build", "--release", "--locked", "-j", "2",
            "--target-dir", target, "--bin", "code-bm25-mcp", "--bin", "phase723-probe",
        ], cwd=candidate, check=True)
        shutil.copy2(target / "release/code-bm25-mcp", output / "delta")
        shutil.copy2(target / "release/phase723-probe", output / "probe")
        (output / "prototype.sha256").write_text(bench.digest(HERE / "prototype.patch") + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--target", default=REPO / "target/phase724", type=Path)
    parser.add_argument("--scratch", default=Path("/tmp"), type=Path)
    args = parser.parse_args()
    build(args.output.resolve(), args.target.resolve(), args.scratch.resolve())
