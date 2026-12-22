use super::*;
use crate::search::sqlite_ops::fault;
use rusqlite::{params, Connection, ErrorCode, OpenFlags, OptionalExtension, TransactionBehavior};
use std::{collections::HashMap, time::Duration};

const SCHEMA: &str = "
    CREATE TABLE IF NOT EXISTS sources(
        path TEXT PRIMARY KEY, hash BLOB NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS payload(
        path TEXT PRIMARY KEY, checksum BLOB NOT NULL, data BLOB NOT NULL
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS terms(
        id INTEGER PRIMARY KEY, word TEXT NOT NULL UNIQUE,
        df INTEGER NOT NULL CHECK(typeof(df) = 'integer' AND df >= 0)
    );
    CREATE INDEX IF NOT EXISTS unused_terms ON terms(df) WHERE df = 0;
    CREATE TABLE IF NOT EXISTS corpus(
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        documents INTEGER NOT NULL, length INTEGER NOT NULL
    );
    PRAGMA user_version=1;
";
const TERMS_PER_BATCH: usize = 8192;
const PACKED_PAGE_SIZE: usize = 8192;
const DF_INDEX: &str = "CREATE INDEX multiple_documents ON terms(df) WHERE df>1;
                        PRAGMA user_version=2;";

fn database(error: rusqlite::Error) -> io::Error {
    match error.sqlite_error_code() {
        Some(ErrorCode::DatabaseCorrupt | ErrorCode::NotADatabase) => {
            io::Error::new(io::ErrorKind::InvalidData, error)
        }
        Some(ErrorCode::DiskFull) => fault("capacity", "SQLite database or storage limit reached"),
        Some(ErrorCode::OutOfMemory) => {
            fault("resource_exhausted", "SQLite could not allocate memory")
        }
        Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked) => {
            fault("cache_busy", "SQLite could not acquire its database lock")
        }
        _ => match error {
            rusqlite::Error::InvalidColumnType(..)
            | rusqlite::Error::IntegralValueOutOfRange(..)
            | rusqlite::Error::FromSqlConversionFailure(..)
            | rusqlite::Error::QueryReturnedNoRows => {
                io::Error::new(io::ErrorKind::InvalidData, error)
            }
            _ => io::Error::other(error),
        },
    }
}

pub(super) fn search(
    root: &Path,
    terms: &[String],
    limit: usize,
    scope: &Scope<'_>,
    index: &sqlite_cache::Index<'_>,
) -> io::Result<SearchOutcome> {
    // This single-request process has not initialized SQLite. Statement rollback stays in RAM.
    let config = unsafe {
        rusqlite::ffi::sqlite3_config(rusqlite::ffi::SQLITE_CONFIG_STMTJRNL_SPILL, -1i32)
    };
    if config != rusqlite::ffi::SQLITE_OK {
        return Err(io::Error::other(format!(
            "SQLite statement journal configuration failed ({config})"
        )));
    }
    let mut db = Connection::open_with_flags(
        &index.file,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX
            | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )
    .map_err(database)?;
    db.busy_timeout(Duration::ZERO).map_err(database)?;
    db.set_prepared_statement_cache_capacity(24);
    db.pragma_update(None, "page_size", PACKED_PAGE_SIZE)
        .map_err(database)?;
    // SQLite recovers a hot rollback journal on opening the transaction.
    db.execute_batch(
        "PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL;
         PRAGMA cache_size=-4096; PRAGMA mmap_size=0;
         PRAGMA temp_store=MEMORY; PRAGMA trusted_schema=OFF;",
    )
    .map_err(database)?;
    let page_size: u64 = db
        .pragma_query_value(None, "page_size", |row| row.get(0))
        .map_err(database)?;
    let pages = index.db_limit / page_size;
    let cap: u64 = db
        .pragma_update_and_check(None, "max_page_count", pages, |row| row.get(0))
        .map_err(database)?;
    if cap > pages {
        return Err(fault(
            "capacity",
            "existing SQLite index exceeds its page allowance",
        ));
    }
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(database)?;
    let version: u32 = tx
        .pragma_query_value(None, "user_version", |row| row.get(0))
        .map_err(database)?;
    match version {
        0 if db_is_empty(&tx)? => {
            tx.execute_batch(SCHEMA).map_err(database)?;
            tx.execute_batch(DF_INDEX).map_err(database)?;
        }
        2 => {}
        _ => return Err(invalid("unsupported SQLite index version")),
    }
    let sources = snapshot_with(root, SourceMode::Disk)?;
    let previous = load_sources(&tx)?;
    let saved = tx
        .query_row(
            "SELECT documents,length FROM corpus WHERE singleton=1",
            [],
            |row| {
                Ok(Totals {
                    documents: row.get(0)?,
                    length: row.get(1)?,
                })
            },
        )
        .optional()
        .map_err(database)?;
    // Only a newly created schema can legitimately lack the corpus row.
    // Reusing old payloads with zero totals silently corrupts BM25 after an edit.
    if version != 0 && saved.is_none() {
        return Err(invalid("missing corpus statistics"));
    }
    let mut totals = saved.unwrap_or_default();
    let mut writer = Writer::new(&tx, saved.is_none());
    let mut changed = saved.is_none();
    for (old, new) in changes(&previous, &sources) {
        changed = true;
        if let Some(old) = old {
            let (checksum, bytes) = tx
                .prepare_cached("SELECT checksum,data FROM payload WHERE path=?")
                .map_err(database)?
                .query_row([&old.path], |row| {
                    Ok((row.get::<_, Vec<u8>>(0)?, row.get::<_, Vec<u8>>(1)?))
                })
                .map_err(database)?;
            verify(&checksum, &bytes)?;
            totals.adjust(&bytes, false, |id, n| writer.record(id, n, false))?;
            execute(&tx, "DELETE FROM sources WHERE path=?", [&old.path])?;
            execute(&tx, "DELETE FROM payload WHERE path=?", [&old.path])?;
        }
        if let Some(new) = new {
            let bytes = build_file(new, root, |word| writer.intern(word))?;
            totals.adjust(&bytes, true, |id, n| writer.record(id, n, true))?;
            execute(
                &tx,
                "INSERT INTO sources VALUES (?,?)",
                params![new.path, new.hash.as_bytes()],
            )?;
            execute(
                &tx,
                "INSERT INTO payload VALUES (?,?,?)",
                params![new.path, blake3::hash(&bytes).as_bytes(), bytes],
            )?;
        }
    }
    if changed {
        writer.flush()?;
        execute(&tx, "DELETE FROM terms WHERE df=0", [])?;
        let sql = if totals.documents <= 1 {
            "SELECT EXISTS(SELECT 1 FROM terms WHERE df>?)"
        } else {
            "SELECT EXISTS(SELECT 1 FROM terms WHERE df>1 AND df>?)"
        };
        let outside: bool = tx
            .query_row(sql, [totals.documents], |row| row.get(0))
            .map_err(database)?;
        if outside {
            return Err(invalid("document frequency outside corpus"));
        }
        execute(
            &tx,
            "INSERT OR REPLACE INTO corpus VALUES (1,?,?)",
            params![totals.documents, totals.length],
        )?;
    }

    let ranking = rank(
        &DiskStore { db: &tx },
        totals,
        &sources,
        terms,
        limit,
        scope,
    )?;
    let results = ranking.results(root, &sources, terms, SourceMode::Disk)?;
    tx.commit().map_err(database)?;
    Ok(SearchOutcome {
        results,
        index: if changed {
            IndexState::Rebuilt
        } else {
            IndexState::Reused
        },
    })
}

fn db_is_empty(db: &Connection) -> io::Result<bool> {
    db.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM sqlite_schema)",
        [],
        |row| row.get(0),
    )
    .map_err(database)
}

fn execute(db: &Connection, sql: &str, arguments: impl rusqlite::Params) -> io::Result<usize> {
    db.prepare_cached(sql)
        .map_err(database)?
        .execute(arguments)
        .map_err(database)
}

fn load_sources(db: &Connection) -> io::Result<Vec<Source>> {
    let mut statement = db
        .prepare_cached("SELECT path,hash FROM sources ORDER BY path")
        .map_err(database)?;
    let mut rows = statement.query([]).map_err(database)?;
    let mut sources = Vec::new();
    while let Some(row) = rows.next().map_err(database)? {
        let path: String = row.get(0).map_err(database)?;
        let hash = row
            .get_ref(1)
            .and_then(|value| {
                value.as_blob().map_err(|_| {
                    rusqlite::Error::InvalidColumnType(1, "hash".to_owned(), value.data_type())
                })
            })
            .map_err(database)?;
        let hash = hash
            .try_into()
            .map_err(|_| invalid("invalid source hash"))?;
        sources.push(Source {
            path,
            hash: blake3::Hash::from_bytes(hash),
        });
    }
    Ok(sources)
}

fn verify(checksum: &[u8], bytes: &[u8]) -> io::Result<()> {
    if checksum != blake3::hash(bytes).as_bytes() {
        return Err(invalid("file record checksum mismatch"));
    }
    Ok(())
}

struct Writer<'a> {
    db: &'a Connection,
    ids: HashMap<String, u32>,
    pending: HashMap<u32, i64>,
    fast_initial: bool,
}

impl<'a> Writer<'a> {
    fn new(db: &'a Connection, initial: bool) -> Self {
        Self {
            db,
            ids: HashMap::new(),
            pending: HashMap::new(),
            fast_initial: initial,
        }
    }

    fn intern(&mut self, word: &str) -> io::Result<u32> {
        if let Some(&id) = self.ids.get(word) {
            return Ok(id);
        }
        let id = if self.fast_initial
            && execute(
                self.db,
                "INSERT INTO terms(word,df) VALUES (?,1) ON CONFLICT(word) DO NOTHING",
                [word],
            )? == 1
        {
            let id = u32::try_from(self.db.last_insert_rowid()).map_err(io::Error::other)?;
            // Offset the first DF contribution already stored with the new term.
            self.pending.insert(id, -1);
            if self.pending.len() >= TERMS_PER_BATCH {
                self.flush()?;
            }
            id
        } else {
            let known = self
                .db
                .prepare_cached("SELECT id FROM terms WHERE word=?")
                .map_err(database)?
                .query_row([word], |row| row.get(0))
                .optional()
                .map_err(database)?;
            match known {
                Some(id) => id,
                None => {
                    execute(self.db, "INSERT INTO terms(word,df) VALUES (?,0)", [word])?;
                    u32::try_from(self.db.last_insert_rowid()).map_err(io::Error::other)?
                }
            }
        };
        if self.ids.len() == TERMS_PER_BATCH {
            self.ids.clear();
        }
        if word.len() <= 128 {
            self.ids.insert(word.to_owned(), id);
        }
        Ok(id)
    }

    fn record(&mut self, id: u32, n: usize, add: bool) -> io::Result<()> {
        let count = i64::try_from(n).map_err(io::Error::other)?;
        let pending = self.pending.entry(id).or_default();
        *pending = pending
            .checked_add(if add { count } else { -count })
            .ok_or_else(|| invalid("term frequency delta overflow"))?;
        if self.pending.len() >= TERMS_PER_BATCH {
            self.flush()?;
        }
        Ok(())
    }

    fn flush(&mut self) -> io::Result<()> {
        let mut statement = self
            .db
            .prepare_cached("UPDATE terms SET df=df+? WHERE id=?")
            .map_err(database)?;
        for (id, count) in self.pending.drain() {
            if count != 0 && statement.execute(params![count, id]).map_err(database)? != 1 {
                return Err(invalid("unknown term ID"));
            }
        }
        Ok(())
    }
}

struct DiskStore<'a> {
    db: &'a Connection,
}

impl Store for DiskStore<'_> {
    fn query_term(&self, word: &str) -> io::Result<Option<(u32, usize)>> {
        self.db
            .prepare_cached("SELECT id,df FROM terms WHERE word=?")
            .map_err(database)?
            .query_row([word], |row| Ok((row.get(0)?, row.get(1)?)))
            .optional()
            .map_err(database)
    }

    fn visit(
        &self,
        sources: &[Source],
        scope: &Scope<'_>,
        mut visitor: impl FnMut(usize, &[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        let mut statement = self
            .db
            .prepare_cached("SELECT path,checksum,data FROM payload ORDER BY path")
            .map_err(database)?;
        let mut rows = statement.query([]).map_err(database)?;
        for (i, source) in sources.iter().enumerate() {
            let row = rows
                .next()
                .map_err(database)?
                .ok_or_else(|| invalid("missing file record"))?;
            let path = row
                .get_ref(0)
                .map_err(database)?
                .as_str()
                .map_err(|_| invalid("invalid file path in index"))?;
            if path != source.path {
                return Err(invalid("file record disagrees with manifest"));
            }
            if scope.contains(path) {
                let checksum = row
                    .get_ref(1)
                    .map_err(database)?
                    .as_blob()
                    .map_err(|_| invalid("invalid checksum in index"))?;
                let bytes = row
                    .get_ref(2)
                    .map_err(database)?
                    .as_blob()
                    .map_err(|_| invalid("invalid payload in index"))?;
                verify(checksum, bytes)?;
                visitor(i, bytes)?;
            }
        }
        if rows.next().map_err(database)?.is_some() {
            return Err(invalid("unexpected file record"));
        }
        Ok(())
    }
}
