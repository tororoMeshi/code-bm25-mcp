#!/usr/bin/env python3
"""Build Phase 3 executables from a fixed baseline in an isolated source tree."""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "bench-phase1"))
from run import BASELINE_REVISION, export_revision

MODES = ("baseline", "compact", "streaming")
SERVER = "code-bm25-mcp"
PROBE = "phase3-probe"


def build(source, target, destination, bins, *, stream=False):
    cmd = ["cargo", "build", "--release", "--locked", "--target-dir", target]
    if stream:
        cmd.extend(("--features", "phase3-stream"))
    for binary in bins:
        cmd.extend(("--bin", binary))
    subprocess.run(cmd, cwd=source, check=True)
    destination.mkdir()
    for binary in bins:
        shutil.copy2(target / "release" / binary, destination / binary)


def replace_once(path, original, replacement):
    text = path.read_text(encoding="utf-8")
    if text.count(original) != 1:
        raise ValueError(f"expected one {original!r} in {path}")
    path.write_text(text.replace(original, replacement), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new executable directory")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="bm25-phase3-build-") as temporary:
        source = Path(temporary) / "source"
        target = Path(temporary) / "target"
        export_revision(BASELINE_REVISION, source)
        build(source, target, output / "baseline", [SERVER])

        # Reuse the exact MCP entry point, input validation and logging.
        main = source / "src/main.rs"
        replace_once(main, "mod search;", '#[path = "phase3/mod.rs"]\nmod search;')
        old = 'search::IndexState::Rebuilt => "rebuilt",'
        replace_once(main, old, old + '\n                search::IndexState::Scanned => "scanned",')
        with (source / "Cargo.toml").open("a", encoding="utf-8") as manifest:
            manifest.write("\n[features]\nphase3-stream = []\n")
        prototype = source / "src/phase3"
        prototype.mkdir()
        for name in ("search.rs", "compact.rs", "streaming.rs"):
            shutil.copy2(HERE / name, prototype / ("mod.rs" if name == "search.rs" else name))
        bin_dir = source / "src/bin"
        bin_dir.mkdir()
        shutil.copy2(HERE / "probe.rs", bin_dir / f"{PROBE}.rs")
        build(source, target, output / "compact", [SERVER, PROBE])
        build(source, target, output / "streaming", [SERVER, PROBE], stream=True)


if __name__ == "__main__":
    main()
