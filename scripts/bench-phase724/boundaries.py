"""Regression checks for TF encoding, exact DF bounds, and index permissions."""

import hashlib
import json
import os
import sqlite3
import stat

from build724 import bench
from verify import probe, require


def verify_boundaries(work, binaries, db_path):
    root = work / "tree"
    root.mkdir()
    bench.git("init", "-q", "--template=", cwd=root)
    source = root / "body.rs"
    extra = root / "extra.rs"
    source.write_text(" ".join(["repeat"] * 256 + ["tiny"]) + "\n")
    extra.write_text("tiny other\n")
    cache = work / "cache"
    cache.mkdir()

    def rebuild(query):
        with probe(binaries["probe"], root, work / "reference", "stock") as fresh:
            return fresh(query, None, True)

    with probe(binaries["probe"], root, cache, "disk") as delta:
        query = "repeat tiny"
        require(delta(query, None, True) == rebuild(query), "TF above 255 must round-trip")
        db = db_path(cache)
        lock = db.parent.parent / "lock"
        modes = {name: oct(stat.S_IMODE(path.stat().st_mode)) for name, path in
                 {"index": db, "active": db.parent, "namespace": lock.parent, "lock": lock}.items()}
        require(modes == {"index": "0o600", "active": "0o700", "namespace": "0o700", "lock": "0o600"},
                f"unexpected index modes: {modes}")
        with sqlite3.connect(db) as connection:
            packed = {}
            for name, payload in connection.execute("SELECT path,data FROM payload"):
                path_header = int.from_bytes(payload[:4], "little")
                path_width = 4 if path_header & (1 << 31) else 8
                offset = 4 + (path_header & ((1 << 31) - 1)) * path_width + 12
                packed[name] = bool(int.from_bytes(payload[offset:offset + 4], "little") & (1 << 31))
            require(packed == {"body.rs": False, "extra.rs": True}, "unexpected TF format")
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT EXISTS(SELECT 1 FROM terms WHERE df>1 AND df>?)", (2,),
            ).fetchall()
            require(any("multiple_documents" in row[-1] for row in plan), "DF range index missing")

        rejected = {}
        for count, text in ((2, "tiny new\n"), (1, ""), (0, None)):
            # A logically orphaned term exercises validation outside the query and changed IDs.
            with sqlite3.connect(db) as connection:
                connection.execute("INSERT INTO terms(word,df) VALUES ('orphaned',?)", (count + 1,))
            if text is None:
                source.unlink()
            else:
                extra.write_text(text)
            result = delta(query, None, True, error=True)
            require("document frequency outside corpus" in str(result), f"bad DF accepted at {count} docs")
            rejected[str(count)] = result
            require(delta(query, None, True) == rebuild(query), f"DF recovery differs at {count} docs")
            db = db_path(cache)
        require(len(list(db.parent.parent.glob("quarantine-*"))) == 3, "missing DF quarantines")
        os.chmod(db, 0o644)
        insecure = delta(query, None, False, error=True)
        require("owner-only" in str(insecure), "readable DB accepted")
        os.chmod(db, 0o600)
        require(delta(query, None, True) == rebuild(query), "retry after chmod differs")
        with sqlite3.connect(db) as connection:
            # The deleted zero-DF seed forces subsequent IDs outside the compact encoding.
            connection.execute("INSERT INTO terms(id,word,df) VALUES (16777215,'idseed',0)")
        extra.write_text("small token\n")
        require(delta("small", None, True) == rebuild("small"), "wide term ID must round-trip")
        with sqlite3.connect(db) as connection:
            max_id = connection.execute("SELECT max(id) FROM terms").fetchone()[0]
            require(max_id > 0x00ff_ffff, "wide ID fallback not exercised")

    return {"file_modes": modes, "packed_body": packed, "df_index_plan": plan,
            "df_rejections_and_rebuilds": rejected, "insecure_db_rejected": insecure,
            "wide_id_max": max_id}


def verify_churn_stats(work, binaries):
    root = work / "tree"
    root.mkdir()
    bench.git("init", "-q", "--template=", cwd=root)
    source = root / "turnover.rs"
    result = []
    with probe(binaries["probe"], root, work / "reference", "stock") as fresh:
        with probe(binaries["probe"], root, work / "delta", "disk") as delta:
            for generation in range(41):
                term = f"lexicon{generation:04}"
                source.write_text("".join(
                    f"common {term} row{line:05} {term}word{line:05}\n" for line in range(2048)))
                query = f"common {term}"
                expected = fresh(query, None, True)
                actual = delta(query, None, True)
                require(actual == expected, f"turnover generation {generation} differs from full reconstruction")
                digest = hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).hexdigest()
                result.append({"generation": generation, "sha256": digest,
                               "documents": actual["stats"]["document_count"],
                               "terms": len(actual["stats"]["document_frequency"])})
    return result
