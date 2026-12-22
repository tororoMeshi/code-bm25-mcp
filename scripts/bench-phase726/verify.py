#!/usr/bin/env python3
"""Exercise the SQLite trial through MCP in disposable repositories and caches."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval-phase2"))
import evaluate as ev

STORE = "code-bm25-mcp-sqlite-v1"
QUERY = "needle common"
CALL = {"name": "search_code", "arguments": {"query": QUERY, "top_k": 50}}
HOT_HEADER = bytes.fromhex("d9d505f920a163d7")


def db_path(cache):
    (db,) = (cache / STORE).glob("*/active/index.sqlite")
    return db


def check_integrity(db):
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def sqlite_documents(conn):
    words = dict(conn.execute("SELECT id,word FROM terms"))
    documents = []
    for path, data in conn.execute("SELECT path,data FROM payload ORDER BY path"):
        numbers = iter(number for (number,) in struct.iter_unpack("<I", data))

        def frequencies(header):
            if header & (1 << 31):
                return {words[item >> 8]: item & 255
                        for item in (next(numbers) for _ in range(header & ~(1 << 31)))}
            return {words[next(numbers)]: next(numbers) for _ in range(header)}

        path_tf = frequencies(next(numbers))
        for line in numbers:
            end_line, length = next(numbers), next(numbers)
            documents.append({"path": path, "line": line, "end_line": end_line, "length": length,
                              "path_tf": path_tf, "body_tf": frequencies(next(numbers))})
    return documents


def quality(work, binary):
    baseline = json.loads((ev.REPO / "docs/benchmarks/phase6-data/quality.json").read_bytes())
    qrels = (ev.HERE / "qrels.json").read_bytes()
    assert hashlib.sha256(qrels).hexdigest() == baseline["qrels_sha256"]
    stock, probe = ev.build(work / "build", "ba820706e9efaff0bc6c804874ca7a099989525f")
    evaluator = ev.evaluate_queries

    def evaluate_sqlite(server, probe, root, cache, label, cases, checks):
        data = evaluator(server, probe, root, cache, label, cases, checks)
        expected = data["stats"]
        db = db_path(server.cache)
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            manifest = [row[0] for row in conn.execute("SELECT path FROM sources ORDER BY path")]
            frequencies = dict(conn.execute("SELECT word,df FROM terms"))
            totals = conn.execute("SELECT documents,length FROM corpus").fetchone()
            payload = [row[0] for row in conn.execute("SELECT path FROM payload ORDER BY path")]
            documents = sqlite_documents(conn)
        checks.equal(label + "/sqlite_manifest", expected["manifest"], manifest)
        checks.equal(label + "/sqlite_payload", expected["manifest"], payload)
        checks.equal(label + "/sqlite_df", expected["document_frequency"], frequencies)
        checks.equal(label + "/sqlite_totals", [expected["document_count"],
                     sum(doc["length"] for doc in expected["documents"])], list(totals))
        checks.equal(label + "/sqlite_tf", expected["documents"], documents)
        return data

    results = {}
    reference = None
    for mode, executable in (("stock", stock), ("disk", binary)):
        folder = work / mode
        folder.mkdir()
        with patch.dict(ev.RUNTIME_ENV, {"BM25_DIFF_MODE": mode}), patch.object(
            ev, "evaluate_queries", evaluate_sqlite if mode == "disk" else evaluator
        ):
            records, metrics, corpora, checks = ev.collect(folder, (executable, probe), json.loads(qrels))
        checks.equal("Phase 6 corpus fingerprints", baseline["corpus_sha256"], corpora)
        checks.equal("Phase 6 retrieval metrics", baseline["quality"]["candidate"], metrics)
        if reference is not None:
            equivalent = ev.compare(reference[0], records)
            equivalent.equal("corpus fingerprints", reference[1], corpora)
            equivalent.equal("retrieval metrics", reference[2], metrics)
            assert not equivalent.failures, equivalent.failures
            results["equivalence"] = equivalent.count
        assert not checks.failures, checks.failures
        results[mode] = checks.count
        reference = records, corpora, metrics
    results["extra_freshness_and_boundaries"] = edge_cases(work, binary, stock, probe, evaluate_sqlite)
    return results


def edge_cases(work, binary, stock_binary, probe, evaluator):
    root, cache = tree_at(work / "edges"), work / "edge-cache"
    body = root / "body.rs"
    body.write_text("repeat " * 256 + "tiny\n")
    ignored = root / "untracked.tmp"
    ignored.write_text("tiny common\n")
    ignore = root / ".gitignore"
    ignore.write_text("*.tmp\n")
    ev.git("add", ".", cwd=root)
    ev.git("-c", "user.name=Trial", "-c", "user.email=trial@example.invalid", "commit", "-qm", "one", cwd=root)
    revision = ev.git("rev-parse", "HEAD", cwd=root).decode().strip()
    cases = {"wide_tf": ("repeat tiny", None, 50), "narrow_scope": ("tiny", "body.rs", 1),
             "untracked": ("common", None, 50)}
    checks = ev.Checks()
    with server(binary, root, cache) as disk, server(stock_binary, root, work / "edge-stock", mode="stock") as stock:
        def compare(label):
            for query, scope, k in cases.values():
                checks.equal(label + "/mcp", ev.mcp_search(stock, query, scope, k),
                             ev.mcp_search(disk, query, scope, k))
            evaluator(disk, probe, root, work / "edge-probe", label, cases, checks)

        compare("initial_wide_tf")
        ignore.write_text("# include untracked files\n")
        compare("ignore_includes")
        body.write_text("needle tiny\n")
        ev.git("add", ".gitignore", "body.rs", cwd=root)
        ev.git("-c", "user.name=Trial", "-c", "user.email=trial@example.invalid", "commit", "-qm", "two", cwd=root)
        compare("new_commit")
        ev.git("switch", "--detach", revision, cwd=root)
        compare("checkout_previous_commit")
        body.write_bytes(b"binary\0")
        compare("binary_transition")
        body.write_bytes(b"not utf8\xff")
        compare("non_utf8_transition")
        with sqlite3.connect(db_path(cache)) as conn:
            conn.execute("INSERT INTO terms(id,word,df) VALUES (16777215,'idseed',0)")
        body.write_text("brandnew tiny\n")
        cases["wide_id"] = ("brandnew", None, 50)
        compare("wide_id")
        with sqlite3.connect(db_path(cache)) as conn:
            assert conn.execute("SELECT id FROM terms WHERE word='brandnew'").fetchone()[0] > 0x00ff_ffff
    assert not checks.failures, checks.failures
    return checks.count


@contextmanager
def server(binary, root, cache, mode="disk", **settings):
    with patch.dict(ev.RUNTIME_ENV, {"BM25_DIFF_MODE": mode, **settings}):
        service = ev.Server(binary, root, cache, 2048, 15).__enter__()
    try:
        service.initialize()
        yield service
    finally:
        service.__exit__()


def request(service):
    return ev.mcp_search(service, QUERY, None, 50)


def receive(service, request_id):
    response = service.receive("search_code")
    assert response["id"] == request_id, response
    return response


def expect_error(service, code):
    response = receive(service, service.send_request("tools/call", CALL))
    assert response.get("error", {}).get("message", "").startswith(code + ":"), response


def tree_at(path):
    path.mkdir()
    ev.git("init", "-q", "--template=", cwd=path)
    (path / "single.rs").write_text("needle common\n")
    return path


def wide(path, count=360):
    path.mkdir()
    for i in range(count):
        (path / f"generated{i:04}.rs").write_text("".join(
            f"needle common entry{i:04} token{i:04}a{j:04} part{i:04}b{j:04} extra{i:04}c{j:04}\n"
            for j in range(384)
        ))


def prune(binary, root, cache):
    return subprocess.run([binary, "--sqlite-prune"], cwd=root, text=True, capture_output=True,
                          timeout=5, env={**ev.RUNTIME_ENV, "XDG_CACHE_HOME": str(cache)})


def wait_for(predicate, *, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.002)
    raise TimeoutError("fault injection condition was not reached")


def worker_pid(service):
    children = Path(f"/proc/{service.proc.pid}/task").glob("*/children")
    for path in children:
        for pid in path.read_text().split():
            try:
                if b"--sqlite-worker" in Path(f"/proc/{pid}/cmdline").read_bytes():
                    return int(pid)
            except FileNotFoundError:
                pass
    return None


def stopped(pid):
    # A zombie has stopped executing but still needs to be reaped.
    return not Path(f"/proc/{pid}").exists()


def git_gate(work):
    """Pause git ls-files after the worker has acquired storage admission."""
    tools = work / "bin"
    tools.mkdir()
    git = tools / "git"
    git.write_text('''#!/bin/sh
if [ "$1" = ls-files ]; then
    echo "$$" > "$BM25_TEST_READY"
    while [ ! -e "$BM25_TEST_RELEASE" ]; do sleep 0.02; done
fi
exec /usr/bin/git "$@"
''')
    git.chmod(0o700)
    ready, release = work / "ready", work / "release"
    return ready, release, {
        "PATH": f"{tools}:{ev.RUNTIME_ENV['PATH']}",
        "BM25_TEST_READY": str(ready),
        "BM25_TEST_RELEASE": str(release),
    }


def faults(work, binary):
    root, other = tree_at(work / "tree"), tree_at(work / "other")
    cache = work / "cache"
    with server(binary, root, work / "stock-cache", mode="stock") as stock:
        expected = request(stock)
    with server(binary, root, cache, BM25_SQLITE_LOCK_MS="150") as normal:
        assert request(normal) == expected
        db = db_path(cache)
        original = db.read_bytes()
        lock = cache / STORE / "lock"
        key = db.parent.parent.name
        identity = lock.stat().st_ino
        for path, mode in ((cache, 0o777), (cache / STORE, 0o755), (db.parent, 0o755), (db, 0o644), (lock, 0o644)):
            previous = path.stat().st_mode & 0o777
            path.chmod(mode)
            expect_error(normal, "unsafe_cache")
            path.chmod(previous)
        for path in (cache, lock, db):
            target = path.with_name(path.name + "-target")
            path.rename(target)
            path.symlink_to(target)
            expect_error(normal, "unsafe_cache")
            path.unlink()
            target.rename(path)
        hard = work / "hardlink"
        os.link(db, hard)
        expect_error(normal, "unsafe_cache")
        hard.unlink()
        journal = db.with_name("index.sqlite-journal")
        journal.symlink_to(db)
        expect_error(normal, "unsafe_cache")
        journal.unlink()
        with lock.open("rb") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            start = time.monotonic()
            expect_error(normal, "cache_busy")
            assert 0.12 < time.monotonic() - start < 2
            failed = prune(binary, root, cache)
            assert failed.returncode and "cache_busy" in failed.stderr and db.read_bytes() == original
        ready, release, env = git_gate(work)
        with server(binary, root, cache, BM25_SQLITE_TIMEOUT_MS="4500", **env) as slow, server(
            binary, other, cache, BM25_SQLITE_LOCK_MS="150"
        ) as contender:
            pending = slow.send_request("tools/call", CALL)
            wait_for(ready.exists)
            queued = {slow.send_request("tools/call", CALL) for _ in range(2)}
            rejected = slow.receive("search_code")
            assert rejected["id"] in queued and "queue is full" in rejected["error"]["message"]
            queued.remove(rejected["id"])
            expect_error(normal, "cache_busy")
            expect_error(contender, "cache_busy")
            release.touch()
            after = [slow.receive("search_code") for _ in range(2)]
            assert {item["id"] for item in after if "result" in item} == queued | {pending}
            assert request(contender) == expected
        release.unlink()
        ready.unlink()
        with server(binary, root, cache, BM25_SQLITE_TIMEOUT_MS="600", **env) as slow:
            pending = slow.send_request("tools/call", CALL)
            wait_for(ready.exists)
            pid = wait_for(lambda: worker_pid(slow))
            git_pid = int(ready.read_text())
            response = receive(slow, pending)
            assert response["error"]["message"].startswith("search_timeout:"), response
            wait_for(lambda: stopped(pid) and stopped(git_pid))
        ready.unlink()
        with server(binary, root, cache, **env) as interrupted:
            interrupted.send_request("tools/call", CALL)
            wait_for(ready.exists)
            pid = wait_for(lambda: worker_pid(interrupted))
            git_pid = int(ready.read_text())
            os.kill(interrupted.proc.pid, signal.SIGKILL)
            wait_for(lambda: stopped(pid) and stopped(git_pid))
        assert request(normal) == expected
        temp = cache / STORE / "tmp" / "etilqs_abandoned"
        temp.touch(mode=0o600)
        assert request(normal) == expected and not temp.exists()
        db.write_bytes(b"bad database" * 2048)
        expect_error(normal, "index_quarantined")
        (quarantine,) = (cache / STORE / key).glob("quarantine-*")
        assert not db.exists() and (quarantine / db.name).exists()
        assert request(normal) == expected
        os.utime(quarantine, (0, 0))
        assert request(normal) == expected and not quarantine.exists()
        check_integrity(db)
        db.write_bytes(b"bad database" * 2048)
        expect_error(normal, "index_quarantined")
        (quarantine,) = (cache / STORE / key).glob("quarantine-*")
        with (quarantine / db.name).open("ab") as f:
            f.truncate(12 * 1024**2)
        with server(binary, root, cache, BM25_SQLITE_TREE_MIB="12", BM25_SQLITE_USER_MIB="12") as small:
            # A retained active index from another tree counts toward the user limit.
            (other_db,) = (cache / STORE).glob("*/active/index.sqlite")
            committed = other_db.read_bytes()
            with other_db.open("ab") as f:
                f.truncate(12 * 1024**2)
            expect_error(small, "capacity")
            assert not quarantine.exists()
            other_db.write_bytes(committed)
            assert request(small) == expected
        assert prune(binary, root, cache).returncode == 0
        assert lock.stat().st_ino == identity and not db.exists()
        assert request(normal) == expected

    if os.getuid() != 0:
        with server(binary, root, Path("/usr")) as foreign:
            expect_error(foreign, "unsafe_cache")
    capped = work / "capped"
    with server(binary, root, capped, BM25_SQLITE_TREE_MIB="12", BM25_SQLITE_USER_MIB="12") as small:
        assert request(small) == expected
        capped_db = db_path(capped)
        original = capped_db.read_bytes()
        wide(root / "data", 96)
        expect_error(small, "capacity")
        assert capped_db.read_bytes() == original
        shutil.rmtree(root / "data")
        assert request(small) == expected
    with server(binary, root, cache, BM25_SQLITE_FREE_MIB="1048576") as reserved:
        expect_error(reserved, "capacity")
    return ["permissions", "foreign owner", "symlinks and hardlinks", "local queue and same/different tree contention",
            "lock deadline", "prune while busy and rebuild", "search deadline and parent-death cleanup",
            "temporary cleanup", "corruption quarantine, pressure and TTL", "page cap, user cap and reserve"]


def crash(work, binary):
    root, cache = tree_at(work / "tree"), work / "cache"
    data = root / "data"
    wide(data)
    ev.git("add", ".", cwd=root)
    with server(binary, root, cache) as service, server(binary, root, work / "stock", mode="stock") as stock:
        expected = request(stock)
        assert request(service) == expected
        db = db_path(cache)
        with db.open("rb") as f:
            checksum = hashlib.file_digest(f, "sha256").hexdigest()
        data.rename(work / "deleted")
        wide(root / "replacement")
        journal = db.with_name("index.sqlite-journal")
        pending = service.send_request("tools/call", CALL)

        def spill():
            try:
                with journal.open("rb") as f:
                    return f.read(8) == HOT_HEADER
            except FileNotFoundError:
                return False

        wait_for(spill)
        os.kill(wait_for(lambda: worker_pid(service)), signal.SIGKILL)
        response = receive(service, pending)
        assert response["error"]["message"].startswith("worker_terminated:"), response
        assert journal.exists()
    shutil.rmtree(root / "replacement")
    (work / "deleted").rename(data)
    with server(binary, root, cache) as restarted:
        assert request(restarted) == expected
    assert not journal.exists()
    with db.open("rb") as f:
        assert hashlib.file_digest(f, "sha256").hexdigest() == checksum
    check_integrity(db)
    return ["SIGKILL after rollback journal spill", "restart", "byte-identical rollback", "integrity_check"]


def disk_full(work, binary):
    # Run inside a disposable, size-limited tmpfs. Never fill a shared filesystem.
    mounted = subprocess.check_output(
        ["findmnt", "--noheadings", "--output", "SOURCE", "--target", work, "--types", "tmpfs"], text=True
    ).strip()
    if mounted != "bm25-726-only" or shutil.disk_usage(work).total > 64 * 1024**2:
        raise ValueError("use a private mount namespace with a dedicated tmpfs of at most 64 MiB")
    root, cache = tree_at(work / "tree"), work / "cache"
    ready, release, env = git_gate(work)
    data = root / "data"
    wide(data, 36)
    env["BM25_SQLITE_FREE_MIB"] = "0"
    for stage in ("initial", "update"):
        ready.unlink(missing_ok=True)
        release.unlink(missing_ok=True)
        if stage == "update":
            db = db_path(cache)
            original = db.read_bytes()
            data.rename(work / "before")
            wide(data, 64)
        with server(binary, root, cache, **env) as service:
            pending = service.send_request("tools/call", CALL)
            wait_for(ready.exists)
            filler = work / "filler"
            try:
                with filler.open("wb") as f:
                    os.posix_fallocate(f.fileno(), 0, shutil.disk_usage(work).free - 128 * 1024)
                release.touch()
                response = receive(service, pending)
                assert response.get("error", {}).get("message", "").startswith("capacity:"), response
            finally:
                filler.unlink(missing_ok=True)
        if stage == "update":
            shutil.rmtree(data)
            (work / "before").rename(data)
        with server(binary, root, cache, BM25_SQLITE_FREE_MIB="0") as service, server(
            binary, root, work / "stock", mode="stock"
        ) as stock:
            assert request(service) == request(stock)
        check_integrity(db_path(cache))
        if stage == "update":
            assert db.read_bytes() == original
    return ["ENOSPC after admission during initial build and update", "retry after space restored",
            "byte-identical committed index", "integrity_check"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    suites = {"faults": faults, "crash": crash, "quality": quality, "disk-full": disk_full}
    parser.add_argument("--suite", choices=suites, required=True)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bm25-726-", dir=args.scratch) as directory:
        result = suites[args.suite](Path(directory), args.binary.resolve())
    print(json.dumps({args.suite: result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
