"""Phase 7.2.7 Linux smoke checks. Run unprivileged inside a disposable scope."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import verify as v


def group(pid):
    path = Path(f"/proc/{pid}/cgroup").read_text().strip().removeprefix("0::/")
    return Path("/sys/fs/cgroup") / path


def counters(path):
    return {k: int(n) for k, n in (line.split() for line in path.read_text().splitlines())}


def review(work, binary):
    scope = group(os.getpid())
    limits = {key: (scope / key).read_text().strip() for key in
              ("memory.max", "memory.swap.max", "cpu.max", "pids.max")}
    assert limits == {"memory.max": "1073741824", "memory.swap.max": "0",
                      "cpu.max": "200000 100000", "pids.max": "64"}, limits
    root, cache = v.tree_at(work / "tree"), work / "cache"
    with v.server(binary, root, work / "stock", mode="stock") as baseline:
        expected = v.request(baseline)
    with v.server(binary, root, cache) as service:
        assert v.request(service) == expected
        db = v.db_path(cache)
        original = db.read_bytes()
        hidden = root / "hidden"
        hidden.mkdir()
        (hidden / "new").write_text("needle\n")
        hidden.chmod(0)
        try:
            v.expect_error(service, "source_enumeration")
            assert db.read_bytes() == original
        finally:
            hidden.chmod(0o700)
        assert len(v.request(service)) == 2
        v.ev.git("add", "hidden/new", cwd=root)
        outside = work / "outside"
        hidden.rename(outside)
        hidden.symlink_to(outside, target_is_directory=True)
        result = v.receive(service, service.send_request("tools/call", v.CALL))
        assert "error" in result, result
        hidden.unlink()
        outside.rename(hidden)
        assert len(v.request(service)) == 2
        (hidden / "new").unlink()
        assert v.request(service) == expected
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM corpus")
        conn.close()
        extra = root / "second"
        extra.write_text("other\n")
        v.expect_error(service, "index_quarantined")
        assert not db.exists()
        with v.server(binary, root, work / "stock", mode="stock") as baseline:
            assert v.request(service) == v.request(baseline)
        extra.unlink()
        assert v.request(service) == expected
        v.check_integrity(db)

    ready, release, env = v.git_gate(work)
    with v.server(binary, root, cache, **env) as first, v.server(
            binary, root, cache, BM25_SQLITE_LOCK_MS="0") as second:
        pending = first.send_request("tools/call", v.CALL)
        try:
            pid = v.wait_for(lambda: v.worker_pid(first))
            git = v.wait_for(lambda: ready.read_text().strip() if ready.exists() else None)
            pids = {first.proc.pid, second.proc.pid, pid, int(git)}
            assert len(pids) == 4 and all(group(p) == scope for p in pids)
            assert pids <= set(map(int, (scope / "cgroup.procs").read_text().split()))
            v.expect_error(second, "cache_busy")
            busy = v.prune(binary, root, cache)
            assert busy.returncode and "cache_busy" in busy.stderr
        finally:
            release.touch()
        assert "result" in v.receive(first, pending)
        assert v.request(second) == expected
    assert v.prune(binary, root, cache).returncode == 0
    assert not db.parent.parent.exists()
    with v.server(binary, root, cache, mode="stock") as restored:
        assert v.request(restored) == expected
        (root / "single.rs").write_text("replacement\n")
        assert v.request(restored) == []
    assert not db.exists()
    events = counters(scope / "memory.events")
    tasks = counters(scope / "pids.events")
    assert not any(events[k] for k in ("max", "oom", "oom_kill")) and not tasks["max"]
    return {"limits": limits, "memory_events": events, "pids_events": tasks,
            "scope_members_verified": len(pids), "memory_peak_bytes": int((scope / "memory.peak").read_text()),
            "passed": ["enumeration rollback", "source symlink", "missing corpus quarantine",
                       "rebuild", "shared scope", "lock contention", "prune", "stock rollback and edit"]}


if __name__ == "__main__":
    if not __debug__ or os.geteuid() == 0:
        sys.exit("Run with assertions enabled as a non-root user")
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(review(Path(directory), Path(sys.argv[1]).resolve())))
