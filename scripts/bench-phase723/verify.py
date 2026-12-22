"""Phase 6 replay, per-edit full-index comparison, and transactional fault injection."""

import hashlib
import json
import os
import select
import signal
import sqlite3
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager

from bench import (MODES, REPO, TIMEOUT, db_path, digest, evaluate, git,
                   phase722, settings, start)
from memory import BENCH_QUERY, make_fixture


def require(condition, message):
    if not condition:
        raise ValueError(message)


def quality(work, binaries):
    qrel_bytes = (evaluate.HERE / "qrels.json").read_bytes()
    qrels = json.loads(qrel_bytes)
    qrel_hash = hashlib.sha256(qrel_bytes).hexdigest()
    previous = json.loads((REPO / "docs/benchmarks/phase6-data/quality.json").read_text())
    require(qrel_hash == previous["qrels_sha256"], "Phase 6 qrels mismatch")
    reports = {}
    reference = None
    for mode in MODES:
        folder = work / mode
        folder.mkdir()
        with settings(mode):
            records, metrics, corpora, checks = evaluate.collect(
                folder, (binaries[mode], binaries["probe"]), qrels)
        checks.equal("Phase 6 corpora", previous["corpus_sha256"], corpora)
        checks.equal("Phase 6 quality", previous["quality"]["candidate"], metrics)
        if reference is None:
            reference = records, metrics, corpora
        equivalent = evaluate.compare(reference[0], records)
        equivalent.equal("corpus fingerprints", reference[2], corpora)
        equivalent.equal("all quality metrics", reference[1], metrics)
        reports[mode] = {"internal_and_api_checks": vars(checks), "equivalence": vars(equivalent)}
        require(not checks.failures and not equivalent.failures,
                f"{mode}: {checks.failures[:3]} {equivalent.failures[:3]}")
        require(equivalent.count == 301, "unexpected equivalence count")
        print(f"quality/{mode}: {equivalent.count} equivalent", flush=True)
    return {"qrels_sha256": qrel_hash, "corpus_sha256": reference[2],
            "score_tolerance": evaluate.SCORE_TOLERANCE, "runs": reports}


@contextmanager
def probe(binary, root, cache, mode, **extra):
    with settings(mode, **extra) as env, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(
            ["prlimit", "--as=3221225472:3221225472", "--core=0:0", "--", binary, "--sequence"],
            cwd=root, env={**env, "XDG_CACHE_HOME": str(cache)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        ) as process:
            def call(query, scope, stats, *, error=False):
                arguments = {"query": query, "path": scope, "stats": stats}
                process.stdin.write(json.dumps(arguments).encode() + b"\n")
                process.stdin.flush()
                if not select.select([process.stdout], [], [], TIMEOUT)[0]:
                    process.kill()
                    raise TimeoutError(f"{mode} diagnostic response timed out")
                line = process.stdout.readline()
                require(line, f"{mode} diagnostic process closed stdout")
                response = json.loads(line)
                require(("error" in response) == error, f"{mode} diagnostic response: {str(response)[:350]}")
                return response

            try:
                yield call
            finally:
                process.stdin.close()
                if process.wait(timeout=10):
                    stderr.seek(0)
                    raise ValueError(f"{mode} diagnostic process failed: {stderr.read(800)!r}")


def edits(work, binaries):
    root = work / "tree"
    root.mkdir()
    git("init", "-q", "--template=", cwd=root)
    git("config", "user.name", "Phase 7.2.3", cwd=root)
    git("config", "user.email", "phase723@example.invalid", cwd=root)
    live = root / "alpha"
    live.mkdir()
    path = live / "needle.rs"
    path.write_bytes(b"needle common\r\n" * 22)
    (root / "tie-a.rs").write_text("other common\n")
    (root / "tie-b.rs").write_text("other common\n")
    toggle = root / "hidden.tmp"
    toggle.write_text("toggle common\n")
    ignore = root / ".gitignore"
    ignore.write_text("*.tmp\n")
    git("add", ".gitignore", "alpha", "tie-a.rs", "tie-b.rs", cwd=root)
    git("commit", "-qm", "initial state", cwd=root)
    original_commit = git("rev-parse", "HEAD", cwd=root).decode().strip()
    trace_paths = {mode: work / f"{mode}.ndjson" for mode in MODES[1:]}
    report, checks = [], evaluate.Checks()

    with ExitStack() as stack:
        active = {
            mode: stack.enter_context(probe(binaries["probe"], root, work / f"probe-{mode}", mode,
                                            BM25_DIFF_TRACE=trace_paths[mode] if mode != "stock" else ""))
            for mode in MODES
        }
        servers = {
            mode: stack.enter_context(start(binaries[mode], root, work / f"mcp-{mode}", mode))
            for mode in MODES
        }
        queries = (
            ("needle common needle ポイント", None, 50),
            ("needle common", "alpha", 1),
            ("other common", None, 1),
            ("renamed toggle rare", None, 50),
            ("common", "tie-a.rs", 50),
        )

        def compare(label, written, removed, tokenized):
            first = {}
            details = {}
            for number, (query, scope, k) in enumerate(queries):
                fresh = active["stock"](query, scope, True)
                checked = {}
                for mode in MODES:
                    observed = fresh if mode == "stock" else active[mode](query, scope, True)
                    checks.equal(f"{label}/{number}/{mode}/snapshot", fresh, observed)
                    mcp = evaluate.mcp_search(servers[mode], query, scope, k)
                    checks.equal(f"{label}/{number}/{mode}/mcp", fresh["results"][:k], mcp)
                    if mode != "stock" and number == 0:
                        state = json.loads(trace_paths[mode].read_text().splitlines()[-1])
                        want = (written, removed, tokenized)
                        got = (state["written"], state["removed"], state["retokenized"])
                        checks.equal(f"{label}/{mode}/delta_counts", want, got)
                        details[mode] = state
                    checked[mode] = len(observed["results"])
                first[str(number)] = checked
            report.append({"edit": label, "positive_candidates": first, "delta": details})

        compare("initial", 4, 0, 4)
        base = path.read_bytes()
        stamp = path.stat()
        path.write_bytes(base.replace(b"needle", b"newkey", 1))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        require(path.stat().st_mtime_ns == stamp.st_mtime_ns and path.stat().st_size == stamp.st_size,
                "same-mtime edit failed")
        compare("same_size_same_mtime", 1, 1, 1)
        added = live / "plus.rs"
        added.write_text("rare common\n" * 42)
        compare("add_untracked", 1, 0, 1)
        path.rename(live / "renamed.rs")
        renamed = live / "renamed.rs"
        compare("rename", 1, 1, 1)
        added.unlink()
        compare("delete", 0, 1, 0)
        ignore.write_text("# include hidden\n")
        compare("include_ignore_change", 2, 1, 2)
        ignore.write_text("*.tmp\n")
        compare("exclude_ignore_change", 1, 2, 1)
        renamed.write_bytes(b"")
        compare("empty", 1, 1, 0)
        renamed.write_bytes(b"rare\0common")
        compare("nul", 0, 1, 0)
        renamed.write_bytes(b"rare\xffcommon")
        compare("non_utf8", 1, 0, 0)
        renamed.write_text("rare ポイント common\n" * 41)
        (root / "tie-a.rs").write_text("rare other common\n")
        compare("multiple_edits_and_utf8_restore", 2, 2, 2)
        saved = work / "saved-alpha"
        live.rename(saved)
        # The tracked child exists beneath a symlink parent, so the request fails.
        (saved / "needle.rs").write_bytes(base)
        live.symlink_to(saved, target_is_directory=True)
        for mode in MODES:
            active[mode]("common", None, True, error=True)
            mcp_call(servers[mode], error=True)
        live.unlink()
        (saved / "needle.rs").unlink()
        saved.rename(live)
        # Memory discards the request generation. Disk checks the committed one again.
        for mode in MODES:
            result = active[mode]("common", None, True)
            checks.equal(f"restored_parent/{mode}", active["stock"]("common", None, True), result)
            checks.equal(f"restored_parent_mcp/{mode}", mcp_call(servers["stock"]),
                         mcp_call(servers[mode]))
        report.append({"edit": "replaced_parent_rejected_then_recovered"})
        git("add", "--all", cwd=root)
        git("commit", "-qm", "changed state", cwd=root)
        git("switch", "--detach", original_commit, cwd=root)
        compare("branch_checkout", 2, 2, 2)

    for mode in MODES:
        with probe(binaries["probe"], root, work / f"probe-{mode}", mode) as restarted:
            current = restarted("common rare", None, True)
            if mode == "stock":
                reference = current
            checks.equal(f"restart/{mode}", reference, current)
    require(not checks.failures, f"edit equivalence failures: {checks.failures[:6]}")
    return {"stages": report, "checks": vars(checks)}


SEARCH_CALL = {"name": "search_code", "arguments": {"query": BENCH_QUERY, "top_k": 8}}


def mcp_response(server, request_id, *, error=False):
    response = server.receive("tools/call")
    require(response["id"] == request_id, "unexpected response ID")
    if error:
        require(response.get("error", {}).get("code") == -32603 and "result" not in response,
                f"expected full request failure: {str(response)[:300]}")
        return response["error"]
    return json.loads(response["result"]["content"][0]["text"])


def mcp_call(server, *, error=False):
    return mcp_response(server, server.send_request("tools/call", SEARCH_CALL), error=error)


def recovery(work, binaries):
    root, fixture = make_fixture(work, "large", file_count=4096)
    changed = root / fixture["changed_file"]
    original = changed.read_bytes()
    cache = work / "disk"
    cache.mkdir()
    with start(binaries["stock"], root, work / "stock", "stock") as stock:
        previous = mcp_call(stock)
        with start(binaries["disk"], root, cache, "disk") as disk:
            require(mcp_call(disk) == previous, "initial disk differs")
            db = db_path(cache)
            with sqlite3.connect(db) as connection:
                connection.execute("""
                    CREATE TRIGGER fail_commit BEFORE INSERT ON corpus
                    BEGIN SELECT RAISE(ABORT, 'phase723 injected update failure'); END
                """)
            before = digest(db)
            changed.write_bytes(original.replace(b"search", b"markaa", 1))
            updated = mcp_call(stock)
            require(updated != previous, "recovery test requires an observable edit")
            denied = mcp_call(disk, error=True)
            require("injected update failure" in denied["message"], "SQLite fault did not fire")
            require(digest(db) == before, "failed update changed committed database")
            with sqlite3.connect(db) as connection:
                connection.execute("DROP TRIGGER fail_commit")
            require(mcp_call(disk) == updated, "retry did not match rebuilt reference")
            changed.write_bytes(original)
            require(mcp_call(disk) == previous, "restore before interruption differed")

        traces = [work / f"concurrent-{index}.ndjson" for index in range(2)]
        changed.write_bytes(original.replace(b"search", b"markaa", 1))
        with ExitStack() as stack:
            servers = [stack.enter_context(start(binaries["disk"], root, cache, "disk",
                                                 BM25_DIFF_TRACE=trace)) for trace in traces]
            requests = [server.send_request("tools/call", SEARCH_CALL) for server in servers]
            for server, request_id in zip(servers, requests, strict=True):
                require(mcp_response(server, request_id) == updated, "concurrent request differed")
            states = sorted(json.loads(trace.read_text().splitlines()[0])["state"] for trace in traces)
            require(states == ["delta", "reused"], "expected one committed update for two requests")
            changed.write_bytes(original)
            require(mcp_call(servers[0]) == previous, "restore after concurrent requests differed")

        before = digest(db)
        replacements = sorted(root.glob("group-*/*.rs"))[:3072]
        originals = {path: path.read_bytes() for path in replacements}
        for path in originals:
            path.unlink()
        ready = work / "before-commit"
        with start(binaries["disk"], root, cache, "disk", BM25_DIFF_PAUSE_BEFORE_COMMIT=ready) as disk:
            disk.send_request("tools/call", SEARCH_CALL)
            deadline = time.monotonic() + 30
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            require(ready.exists(), "interruption point was not reached")
            journal = db.with_name(db.name + "-journal")
            journal_bytes = journal.stat().st_size
            with journal.open("rb") as file:
                header = file.read(8).hex()
            require(header == "d9d505f920a163d7", "rollback journal was not hot")
            response_ready = bool(select.select([disk.proc.stdout], [], [], 0)[0])
            require(not response_ready, "search response was published before commit")
            os.kill(disk.proc.pid, signal.SIGKILL)
        require(disk.proc.returncode == -signal.SIGKILL, "unexpected interruption status")
        for path, data in originals.items():
            path.write_bytes(data)
        trace = work / "recover.ndjson"
        with start(binaries["disk"], root, cache, "disk", BM25_DIFF_TRACE=trace) as disk:
            require(mcp_call(disk) == previous, "interruption rollback did not match stock")
        rolled_back = json.loads(trace.read_text().splitlines()[-1])
        require(rolled_back["state"] == "reused" and rolled_back["retokenized"] == 0,
                "rollback should have preserved the old generation")
        require(digest(db) == before, "recovered database bytes differ")

        # Corrupt a blob without changing its stored digest, then damage the SQLite header.
        with sqlite3.connect(db) as connection:
            connection.execute("UPDATE payload SET data=zeroblob(length(data)) WHERE path=?",
                               (fixture["changed_file"],))
        with start(binaries["disk"], root, cache, "disk") as disk:
            damaged_record = mcp_call(disk, error=True)
            require("checksum mismatch" in damaged_record["message"], "damaged payload was not detected")
            require(mcp_call(disk) == previous, "payload recovery mismatch")
        db = db_path(cache)
        with db.open("r+b") as file:
            file.write(b"Broken database!")
            file.flush()
            os.fsync(file.fileno())
        with start(binaries["disk"], root, cache, "disk") as disk:
            damaged_header = mcp_call(disk, error=True)
            require(mcp_call(disk) == previous, "database header recovery mismatch")
        quarantined = list(db.parent.parent.glob("quarantine-*"))
        require(len(quarantined) == 2, "expected two isolated corrupt generations")
        with sqlite3.connect(db_path(cache)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        require(integrity == "ok", "recovered SQLite index is inconsistent")
        log = cache / "code-bm25-mcp/usage.ndjson"
        log.unlink()
        log.mkdir()
        with start(binaries["disk"], root, cache, "disk") as disk:
            require(mcp_call(disk) == previous, "usage log failure changed search results")
        # An output path that is a file cannot be used as a database namespace.
        blocked = work / "output-file"
        blocked.touch()
        with start(binaries["disk"], root, blocked, "disk") as disk:
            unavailable = mcp_call(disk, error=True)

    return {
        "failed_update": {"error": denied, "database_bytes_unchanged": True, "retry_matches": True},
        "concurrent_processes": {"states": states, "both_match": True},
        "sigkill": {"exit_code": -signal.SIGKILL, "no_partial_response": True,
                    "journal_bytes": journal_bytes, "journal_header_hex": header,
                    "files_deleted_before_kill": len(replacements),
                    "database_bytes_restored": True, "reopened": rolled_back},
        "corruption": {"record_error": damaged_record, "header_error": damaged_header,
                       "quarantined_generations": len(quarantined), "next_requests_match": True,
                       "integrity_check": integrity},
        "unavailable_index_path": unavailable,
        "usage_log_failure_matches": True,
    }


def verify(work, output, binaries):
    for name, fn in (("quality", quality), ("edits", edits), ("recovery", recovery)):
        folder = work / name
        folder.mkdir()
        phase722.write_json(output / f"{name}.json", fn(folder, binaries))
        print(f"{name}: complete", flush=True)
