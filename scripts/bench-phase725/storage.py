#!/usr/bin/env python3
"""Exercise the prototype against a private, size-limited tmpfs."""

import argparse
import fcntl
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bench-phase724"))
from measure import MARKERS, MIB, bench, db_path, publish
from verify import SEARCH_CALL, mcp_call, require


def fill(mount, remaining):
    free = os.statvfs(mount)
    available = free.f_bavail * free.f_frsize
    path = mount / "filler"
    with path.open("wb") as file:
        os.posix_fallocate(file.fileno(), 0, available - remaining)
    return path


def database_hash(db):
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as connection:
        require(connection.execute("PRAGMA integrity_check").fetchone() == ("ok",),
                "committed database failed integrity_check")
    return bench.digest(db)


def disk_full(disk, mount, *, remaining):
    filler = fill(mount, remaining)
    try:
        error = mcp_call(disk, error=True)
        require("database or disk is full" in error["message"].lower(),
                f"did not reproduce SQLITE_FULL: {error}")
        return error
    finally:
        filler.unlink()


def run(work, mount, binaries):
    root, _, _, _, original, set_source, edit = bench.fixture_data(work, 2048)
    cache = mount / "cache"
    cache.mkdir(mode=0o700)
    stock_bin, disk_bin = (binaries / name for name in ("stock", "delta"))
    with bench.start(stock_bin, root, work / "stock-cache", "stock") as stock:
        original_hits = mcp_call(stock)
        edit(MARKERS[0])
        updated_hits = mcp_call(stock)
        require(updated_hits != original_hits, "edit did not affect search")
        set_source(original)
    with bench.start(disk_bin, root, cache, "disk") as disk:
        initial_full = disk_full(disk, mount, remaining=256 * 1024)
        require(mcp_call(disk) == original_hits, "initial retry differed from stock")
        db = db_path(cache)
        namespace = db.parent.parent
        lock = namespace / "lock"
        clean = database_hash(db)
        edit(MARKERS[0])
        update_full = disk_full(disk, mount, remaining=4096)
        require(database_hash(db) == clean, "SQLITE_FULL changed the committed database")
        require(mcp_call(disk) == updated_hits, "update retry differed from stock")
        set_source(original)
        require(mcp_call(disk) == original_hits, "restored input differed from stock")
        clean = database_hash(db)
    modes = {name: oct(stat.S_IMODE(path.stat().st_mode)) for name, path in
             {"db": db, "namespace": namespace, "active": db.parent, "lock": lock}.items()}
    require(modes == {"db": "0o600", "namespace": "0o700", "active": "0o700", "lock": "0o600"},
            f"unexpected private storage permissions: {modes}")
    with bench.start(disk_bin, root, cache, "disk") as disk:
        db.chmod(0o644)
        broad_db = mcp_call(disk, error=True)
        db.chmod(0o600)
        db.parent.chmod(0o755)
        broad_active = mcp_call(disk, error=True)
        db.parent.chmod(0o700)
        cache.chmod(0o777)
        broad_ancestor_accepted = mcp_call(disk) == original_hits
        cache.chmod(0o700)
        saved_lock = lock.with_name("saved-lock")
        lock.rename(saved_lock)
        lock.symlink_to(saved_lock)
        symlink_lock_accepted = mcp_call(disk) == original_hits
        lock.unlink()
        saved_lock.rename(lock)
    saved = work / "saved"
    saved.mkdir()
    removed = list(sorted(root.glob("group-*/*.rs")))[:1500]
    for index, path in enumerate(removed):
        path.rename(saved / str(index))
    ready = work / "before-commit"
    with bench.start(disk_bin, root, cache, "disk", BM25_DIFF_PAUSE_BEFORE_COMMIT=ready) as updating:
        updating.send_request("tools/call", SEARCH_CALL)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        require(ready.exists(), "update did not reach its pause point")
        journal = db.with_name("index.sqlite-journal")
        journal_size = journal.stat().st_size
        journal_mode = oct(stat.S_IMODE(journal.stat().st_mode))
        require(journal_mode == "0o600", "journal permissions were not private")
        with lock.open("rb") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise ValueError("cleanup acquired the lock during an update")
        with bench.start(disk_bin, root, cache, "disk") as waiting:
            waiting.send_request("tools/call", SEARCH_CALL)
            require(not select.select([waiting.proc.stdout], [], [], 2)[0],
                    "contender responded while the lock was held")
            waiting.proc.kill()
        require(not select.select([updating.proc.stdout], [], [], 0)[0],
                "update returned a response before commit")
        updating.proc.kill()
    require(updating.proc.returncode == -signal.SIGKILL, "interruption was not SIGKILL")
    for index, path in enumerate(removed):
        (saved / str(index)).rename(path)
    with bench.start(disk_bin, root, cache, "disk") as disk:
        require(mcp_call(disk) == original_hits, "hot-journal recovery differed from stock")
        require(database_hash(db) == clean, "hot-journal rollback changed the old database")
        with db.open("r+b") as file:
            file.write(b"Broken database!")
            file.flush()
            os.fsync(file.fileno())
        corrupt = mcp_call(disk, error=True)
        quarantine = list(namespace.glob("quarantine-*"))
        require(len(quarantine) == 1 and not db.exists(), "corrupt generation was not isolated")
        require(mcp_call(disk) == original_hits, "rebuild from corruption differed from stock")
        with lock.open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_inode = lock.stat().st_ino
            reclaimed_bytes = db.stat().st_size + sum(
                path.stat().st_size for generation in quarantine for path in generation.iterdir())
            shutil.rmtree(db.parent)
            for generation in quarantine:
                shutil.rmtree(generation)
        require(lock.stat().st_ino == lock_inode, "cleanup replaced the shared lock inode")
        require(mcp_call(disk) == original_hits, "rebuild after cleanup differed from stock")
        database_hash(db)
    return {
        "tmpfs_bytes": os.statvfs(mount).f_blocks * os.statvfs(mount).f_frsize,
        "initial_full": initial_full, "update_full": update_full,
        "old_generation_preserved_after_full": True, "retry_matches_stock": True,
        "modes": {**modes, "journal": journal_mode}, "broad_db": broad_db,
        "broad_active": broad_active, "broad_ancestor_accepted": broad_ancestor_accepted,
        "symlink_lock_accepted": symlink_lock_accepted,
        "cleanup_excluded_during_update": True, "waiting_for_lock_s": 2,
        "sigkill": {"journal_bytes": journal_size, "no_partial_response": True,
                    "rollback_bytes_match": True, "recovered_matches_stock": True},
        "corruption_error": corrupt, "quarantine_removed_under_lock": len(quarantine),
        "active_removed_under_lock": True, "reclaimed_bytes": reclaimed_bytes,
        "integrity_after_rebuild": "ok",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", type=Path, required=True)
    parser.add_argument("--binaries", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    filesystem = subprocess.check_output(["findmnt", "-T", args.mount, "-no", "FSTYPE"],
                                         text=True).strip()
    require(filesystem == "tmpfs" and args.mount.is_mount() and
            os.statvfs(args.mount).f_blocks * os.statvfs(args.mount).f_frsize == 64 * MIB,
            "the test requires a dedicated 64 MiB tmpfs mount")
    require(not any(args.mount.iterdir()), "mount must be empty before the test")
    with tempfile.TemporaryDirectory(prefix="bm25-725-storage-") as temporary:
        publish(args.output, run(Path(temporary), args.mount, args.binaries.resolve()))

if __name__ == "__main__":
    main()
