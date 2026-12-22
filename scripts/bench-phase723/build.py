"""Build the prototypes only in an exported copy of Phase 6."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REVISION = "ba820706e9efaff0bc6c804874ca7a099989525f"


def replace(path, old, new):
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"{path}: expected one match for {old!r}")
    path.write_text(text.replace(old, new))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(work, target):
    from evaluate import export_revision

    source = work / "frozen"
    export_revision(REVISION, source)
    expected = json.loads(
        (REPO / "docs/benchmarks/phase6-data/performance.json").read_text()
    )["source_sha256"]["candidate"]
    if {name: digest(source / name) for name in expected} != expected:
        raise ValueError("Phase 6 source hash mismatch")

    def compile_copy(directory, output, probe=False):
        command = [
            "cargo", "build", "--release", "--locked", "-j", "2",
            "--target-dir", target, "--bin", "code-bm25-mcp",
        ]
        if probe:
            command.extend(["--bin", "phase723-probe"])
        subprocess.run(command, cwd=directory, check=True)
        shutil.copy2(target / "release/code-bm25-mcp", output)
        if probe:
            shutil.copy2(target / "release/phase723-probe", work / "probe")

    compile_copy(source, work / "stock")
    candidate = work / "candidate"
    shutil.copytree(source, candidate)
    search = candidate / "src/search.rs"
    for name in ("delta.rs", "delta_disk.rs", "delta_diagnostics.rs"):
        shutil.copy2(HERE / name, candidate / "src/search" / name)
    shutil.copy2(REPO / "scripts/eval-phase2/compact-diagnostics.rs",
                 candidate / "src/search/compact-diagnostics.rs")
    with (candidate / "src/search/compact.rs").open("a") as file:
        file.write('\n#[allow(dead_code)]\nmod diagnostics {\n    use super::*;\n'
                   '    include!("compact-diagnostics.rs");\n}\n'
                   '#[allow(unused_imports)]\npub(crate) use diagnostics::inspect;\n')
    replace(search, "mod compact;", 'mod compact;\n#[path = "search/delta.rs"]\nmod delta;\n'
            "#[allow(unused_imports)]\npub(crate) use delta::{inspect, diagnostic_backend};")
    replace(search, "    index: Option<compact::Index>,",
            "    index: Option<compact::Index>,\n    delta: delta::Backend,\n    requests: usize,")
    replace(search, "Self { root, index: None }",
            "Self { root, index: None, delta: delta::Backend::from_env(), requests: 0 }")
    replace(search, "        let result = self.search_snapshot(query, top_k, scope);", '''        self.requests += 1;
        let result = if self.delta.enabled() {
            self.delta.search(&self.root, query, top_k, scope, false).map(|(outcome, _)| outcome)
        } else {
            self.search_snapshot(query, top_k, scope)
        };
        if delta::release_after(self.requests) {
            self.index = None;
            self.delta.release();
        }''')
    with (candidate / "Cargo.toml").open("a") as file:
        file.write('\nrusqlite = "=0.32.1"\n')
    shutil.copy2(HERE / "Cargo.lock", candidate / "Cargo.lock")
    driver = candidate / "src/bin/phase723-probe.rs"
    driver.parent.mkdir()
    shutil.copy2(HERE / "probe.rs", driver)
    compile_copy(candidate, work / "delta", probe=True)
    return work / "stock", work / "delta", work / "probe"
