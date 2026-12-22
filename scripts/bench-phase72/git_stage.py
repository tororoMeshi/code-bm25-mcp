#!/usr/bin/env python3
"""Measure the Git child separately on the deterministic Phase 6 fixtures."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench-phase4"))
from memory import RUNTIME_ENV, make_fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scratch", type=Path, default=Path("/tmp"))
    args = parser.parse_args()
    results = []
    command = ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    with tempfile.TemporaryDirectory(prefix="bm25-phase72-git-", dir=args.scratch) as tmp:
        for count in (8192, 81920):
            work = Path(tmp) / str(count)
            work.mkdir()
            root, fixture = make_fixture(work, "large", file_count=count)
            samples = []
            for _ in range(5):
                result = subprocess.run(
                    ["/usr/bin/time", "-f", "%e %U %S %M", *command], cwd=root,
                    env=RUNTIME_ENV, capture_output=True, check=True,
                )
                elapsed, user, system, rss = result.stderr.decode().split()
                if result.stdout.count(b"\0") != count:
                    raise ValueError(f"unexpected Git inventory count in {root}")
                samples.append({
                    "wall_s": float(elapsed), "user_s": float(user), "system_s": float(system),
                    "peak_rss_kib": int(rss), "stdout_bytes": len(result.stdout),
                })
            results.append({"fixture": fixture, "samples": samples})
    with args.output.open("x") as file:
        json.dump({"command": command, "inputs": results}, file, indent=2)
        file.write("\n")


if __name__ == "__main__":
    main()
