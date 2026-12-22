use super::*;
use rusqlite::{params, Connection, ErrorCode, OptionalExtension, TransactionBehavior};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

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

fn database(error: rusqlite::Error) -> io::Error {
    let kind = match error.sqlite_error_code() {
        Some(ErrorCode::DatabaseCorrupt | ErrorCode::NotADatabase) => io::ErrorKind::InvalidData,
        _ => io::ErrorKind::Other,
    };
    io::Error::new(kind, error)
}

fn private_dir(path: &Path) -> io::Result<()> {
    fs::DirBuilder::new()
        .mode(0o700)
        .recursive(true)
        .create(path)?;
    let meta = fs::symlink_metadata(path)?;
    if !meta.is_dir() || meta.permissions().mode() & 0o077 != 0 {
        return Err(io::Error::other("index directory must be owner-only"));
    }
    Ok(())
}

pub(super) fn search(
    root: &Path,
    terms: &[String],
    limit: usize,
    scope: &Scope<'_>,
    stats: bool,
) -> io::Result<(SearchOutcome, serde_json::Value)> {
    let namespace = cache_root()
        .ok_or_else(|| io::Error::other("cache directory unavailable"))?
        .join("phase723-sqlite-v1")
        .join(repository_hash(root));
    private_dir(&namespace)?;
    let lock = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(namespace.join("lock"))?;
    lock.lock()?;
    let active = namespace.join("active");
    private_dir(&active)?;
    let result = search_locked(
        &active.join("index.sqlite"),
        root,
        terms,
        limit,
        scope,
        stats,
    );
    if result
        .as_ref()
        .is_err_and(|e| e.kind() == io::ErrorKind::InvalidData)
    {
        // All connections close before the rename. Move the entire database
        // directory so any journal remains paired with its database.
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_nanos();
        fs::rename(active, namespace.join(format!("quarantine-{stamp}")))?;
    }
    result
}

fn search_locked(
    file: &Path,
    root: &Path,
    terms: &[String],
    limit: usize,
    scope: &Scope<'_>,
    stats: bool,
) -> io::Result<(SearchOutcome, serde_json::Value)> {
    let mut db = Connection::open(file).map_err(database)?;
    db.set_prepared_statement_cache_capacity(24);
    // DELETE journal and FULL sync use SQLite's existing rollback protocol.
    db.execute_batch(
        "PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL;
                      PRAGMA cache_size=-4096; PRAGMA mmap_size=0;
                      PRAGMA temp_store=FILE;",
    )
    .map_err(database)?;
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(database)?;
    let version: u32 = tx
        .pragma_query_value(None, "user_version", |row| row.get(0))
        .map_err(database)?;
    match version {
        0 => tx.execute_batch(SCHEMA).map_err(database)?,
        1 => {}
        _ => return Err(invalid("unsupported SQLite index version")),
    }

    let started = Instant::now();
    let sources = snapshot(root)?;
    let mut trace = Trace {
        snapshot_us: started.elapsed().as_micros(),
        ..Trace::default()
    };
    let started = Instant::now();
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
    let mut totals = saved.unwrap_or_default();
    let mut writer = Writer::new(&tx);
    for (old, new) in changes(&previous, &sources) {
        if let Some(old) = old {
            tx.prepare_cached("SELECT checksum,data FROM payload WHERE path=?")
                .map_err(database)?
                .query_row([&old.path], |row| {
                    Ok((row.get::<_, Vec<u8>>(0)?, row.get::<_, Vec<u8>>(1)?))
                })
                .map_err(database)
                .and_then(|(checksum, bytes)| {
                    verify(&checksum, &bytes)?;
                    totals.adjust(&bytes, false, |id, n| writer.record(id, n, false))
                })?;
            execute(&tx, "DELETE FROM sources WHERE path=?", [&old.path])?;
            execute(&tx, "DELETE FROM payload WHERE path=?", [&old.path])?;
            trace.removed += 1;
        }
        if let Some(new) = new {
            let bytes = build_file(new, root, |word| writer.intern(word), &mut trace)?;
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
            trace.written += 1;
        }
    }
    if saved.is_none() || trace.written + trace.removed != 0 {
        writer.flush()?;
        execute(&tx, "DELETE FROM terms WHERE df=0", [])?;
        let maximum_df: usize = tx
            .query_row("SELECT coalesce(max(df),0) FROM terms", [], |row| {
                row.get(0)
            })
            .map_err(database)?;
        if maximum_df > totals.documents {
            return Err(invalid("document frequency outside corpus"));
        }
        execute(
            &tx,
            "INSERT OR REPLACE INTO corpus VALUES (1,?,?)",
            params![totals.documents, totals.length],
        )?;
        pause_before_commit()?;
    }
    trace.update_us = started.elapsed().as_micros();
    let started = Instant::now();
    let ranking = rank(&*tx, totals, &sources, terms, limit, scope)?;
    trace.score_us = started.elapsed().as_micros();
    let started = Instant::now();
    let results = ranking.results(root, &sources, terms)?;
    trace.snippet_us = started.elapsed().as_micros();
    let report = diagnostics::report(&*tx, totals, &sources, stats)?;
    let started = Instant::now();
    tx.commit().map_err(database)?;
    trace.commit_us = started.elapsed().as_micros();
    let state = trace.finish(saved.is_some(), sources.len(), totals);
    Ok((
        SearchOutcome {
            results,
            index: state,
        },
        report,
    ))
}

fn pause_before_commit() -> io::Result<()> {
    if let Some(signal) = std::env::var_os("BM25_DIFF_PAUSE_BEFORE_COMMIT") {
        fs::write(signal, b"ready\n")?;
        std::thread::sleep(Duration::from_secs(60));
        return Err(io::Error::other("fault injection timed out"));
    }
    Ok(())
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
}

impl<'a> Writer<'a> {
    fn new(db: &'a Connection) -> Self {
        Self {
            db,
            ids: HashMap::new(),
            pending: HashMap::new(),
        }
    }

    fn intern(&mut self, word: &str) -> io::Result<u32> {
        if let Some(&id) = self.ids.get(word) {
            return Ok(id);
        }
        let known = self
            .db
            .prepare_cached("SELECT id FROM terms WHERE word=?")
            .map_err(database)?
            .query_row([word], |row| row.get(0))
            .optional()
            .map_err(database)?;
        let id = if let Some(id) = known {
            id
        } else {
            execute(self.db, "INSERT INTO terms(word,df) VALUES (?,0)", [word])?;
            u32::try_from(self.db.last_insert_rowid()).map_err(io::Error::other)?
        };
        if self.ids.len() == TERMS_PER_BATCH {
            self.ids.clear();
        }
        // Keep the term cache bounded even for a single huge token.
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

impl Store for Connection {
    fn query_term(&self, word: &str) -> io::Result<Option<(u32, usize)>> {
        self.prepare_cached("SELECT id,df FROM terms WHERE word=?")
            .map_err(database)?
            .query_row([word], |row| Ok((row.get(0)?, row.get(1)?)))
            .optional()
            .map_err(database)
    }

    fn dictionary(&self) -> io::Result<Vec<(u32, String, usize)>> {
        let mut statement = self
            .prepare_cached("SELECT id,word,df FROM terms")
            .map_err(database)?;
        let rows = statement
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
            .map_err(database)?;
        rows.collect::<Result<_, _>>().map_err(database)
    }

    fn visit(
        &self,
        sources: &[Source],
        scope: &Scope<'_>,
        mut visitor: impl FnMut(usize, &[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        let mut statement = self
            .prepare_cached("SELECT path,checksum,data FROM payload ORDER BY path")
            .map_err(database)?;
        let mut rows = statement.query([]).map_err(database)?;
        for (i, source) in sources.iter().enumerate() {
            let row = rows
                .next()
                .map_err(database)?
                .ok_or_else(|| invalid("missing file record"))?;
            let path = row.get_ref_unwrap(0).as_str().map_err(io::Error::other)?;
            if path != source.path {
                return Err(invalid("file record disagrees with manifest"));
            }
            if scope.contains(path) {
                let checksum = row.get_ref_unwrap(1).as_blob().map_err(io::Error::other)?;
                let bytes = row.get_ref_unwrap(2).as_blob().map_err(io::Error::other)?;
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
