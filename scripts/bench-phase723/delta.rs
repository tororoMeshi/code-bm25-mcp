//! Isolated file-level delta prototype. Included by build.py in frozen Phase 6.
use super::*;
use std::{collections::HashMap, io::Write, sync::Arc, time::Instant};

#[path = "delta_diagnostics.rs"]
mod diagnostics;
#[path = "delta_disk.rs"]
mod disk;

pub(crate) use diagnostics::{backend as diagnostic_backend, inspect};

pub(crate) enum Backend {
    Stock,
    Memory(Option<Memory>),
    Disk,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(super) fn release_after(request: usize) -> bool {
    std::env::var("BM25_DIFF_RELEASE_AFTER")
        .ok()
        .and_then(|value| value.parse().ok())
        == Some(request)
}

impl Backend {
    pub(super) fn from_env() -> Self {
        match std::env::var("BM25_DIFF_MODE").as_deref() {
            Ok("memory") => Self::Memory(None),
            Ok("disk") => Self::Disk,
            Ok("stock") | Err(std::env::VarError::NotPresent) => Self::Stock,
            _ => panic!("expected BM25_DIFF_MODE=stock, memory, or disk"),
        }
    }

    pub(super) fn enabled(&self) -> bool {
        !matches!(self, Self::Stock)
    }

    pub(super) fn release(&mut self) {
        if let Self::Memory(slot) = self {
            *slot = None;
        }
    }

    pub(super) fn search(
        &mut self,
        root: &Path,
        query: &str,
        limit: usize,
        path: Option<&str>,
        stats: bool,
    ) -> io::Result<(SearchOutcome, serde_json::Value)> {
        let terms = tokenize(query);
        let scope = Scope::new(path);
        if matches!(self, Self::Disk) {
            return disk::search(root, &terms, limit, &scope, stats);
        }
        let Self::Memory(slot) = self else {
            unreachable!("stock uses the frozen search implementation");
        };
        // Own the generation until the request succeeds. A failed in-place update
        // or a failed snippet check invalidates the entire memory index.
        let initialized = slot.is_some();
        let mut index = slot.take().unwrap_or_default();
        let started = Instant::now();
        let sources = snapshot(root)?;
        let mut trace = Trace {
            snapshot_us: started.elapsed().as_micros(),
            ..Trace::default()
        };
        let started = Instant::now();
        let mut totals = index.totals;
        for (old, new) in changes(&index.sources, &sources) {
            if let Some(old) = old {
                let blob = index
                    .files
                    .remove(&old.path)
                    .ok_or_else(|| invalid("missing file"))?;
                index.payload -= blob.len();
                totals.adjust(&blob, false, |term, n| index.words.adjust(term, n, false))?;
                trace.removed += 1;
            }
            if let Some(new) = new {
                let blob = build_file(new, root, |word| index.words.intern(word), &mut trace)?;
                totals.adjust(&blob, true, |term, n| index.words.adjust(term, n, true))?;
                index.payload += blob.len();
                index.files.insert(new.path.clone(), blob);
                trace.written += 1;
            }
        }
        index.words.reclaim();
        index.totals = totals;
        index.sources = sources;
        trace.update_us = started.elapsed().as_micros();
        let started = Instant::now();
        let ranking = rank(&index, index.totals, &index.sources, &terms, limit, &scope)?;
        trace.score_us = started.elapsed().as_micros();
        let started = Instant::now();
        let results = ranking.results(root, &index.sources, &terms)?;
        trace.snippet_us = started.elapsed().as_micros();
        let report = diagnostics::report(&index, index.totals, &index.sources, stats)?;
        trace.payload_bytes = Some(index.payload);
        trace.dictionary_terms = Some(index.words.ids.len());
        trace.dictionary_slots = Some(index.words.entries.len());
        let state = trace.finish(initialized, index.sources.len(), index.totals);
        *slot = Some(index);
        Ok((
            SearchOutcome {
                results,
                index: state,
            },
            report,
        ))
    }
}

#[derive(Default, serde::Serialize)]
struct Trace {
    snapshot_us: u128,
    update_us: u128,
    read_tokenize_encode_us: u128,
    score_us: u128,
    snippet_us: u128,
    commit_us: u128,
    source_count: usize,
    documents: usize,
    total_length: usize,
    retokenized: usize,
    written: usize,
    removed: usize,
    payload_bytes: Option<usize>,
    dictionary_terms: Option<usize>,
    dictionary_slots: Option<usize>,
    state: &'static str,
}

impl Trace {
    fn finish(mut self, initialized: bool, sources: usize, totals: Totals) -> IndexState {
        self.source_count = sources;
        self.documents = totals.documents;
        self.total_length = totals.length;
        let (state, label) = match (initialized, self.written + self.removed) {
            (false, _) => (IndexState::Rebuilt, "initial"),
            (true, 0) => (IndexState::Reused, "reused"),
            (true, _) => (IndexState::Rebuilt, "delta"),
        };
        self.state = label;
        if let Some(path) = std::env::var_os("BM25_DIFF_TRACE") {
            if let (Ok(mut file), Ok(mut data)) = (
                fs::OpenOptions::new().create(true).append(true).open(path),
                serde_json::to_vec(&self),
            ) {
                data.push(b'\n');
                let _ = file.write_all(&data);
            }
        }
        state
    }
}

// A merge over the same sorted manifest used by Phase 6.
fn changes<'a>(
    previous: &'a [Source],
    current: &'a [Source],
) -> impl Iterator<Item = (Option<&'a Source>, Option<&'a Source>)> {
    let mut old = previous.iter().peekable();
    let mut new = current.iter().peekable();
    std::iter::from_fn(move || loop {
        match (old.peek(), new.peek()) {
            (Some(a), Some(b)) => match a.path.cmp(&b.path) {
                Ordering::Less => return Some((old.next(), None)),
                Ordering::Greater => return Some((None, new.next())),
                Ordering::Equal => {
                    let a = old.next()?;
                    let b = new.next()?;
                    if a.hash != b.hash {
                        return Some((Some(a), Some(b)));
                    }
                }
            },
            (Some(_), None) => return Some((old.next(), None)),
            (None, Some(_)) => return Some((None, new.next())),
            (None, None) => return None,
        }
    })
}

#[derive(Clone, Copy, Default)]
struct Totals {
    documents: usize,
    length: usize,
}

fn adjust(value: &mut usize, count: usize, add: bool) -> io::Result<()> {
    *value = if add {
        value.checked_add(count)
    } else {
        value.checked_sub(count)
    }
    .ok_or_else(|| invalid("corpus count overflow or underflow"))?;
    Ok(())
}

impl Totals {
    fn corpus(self) -> CorpusStats {
        CorpusStats {
            documents: self.documents,
            total_length: self.length,
        }
    }

    fn adjust(
        &mut self,
        bytes: &[u8],
        add: bool,
        mut record: impl FnMut(u32, usize) -> io::Result<()>,
    ) -> io::Result<()> {
        let mut documents = 0;
        FileView::new(bytes)?.visit(|path, doc| {
            documents += 1;
            adjust(&mut self.length, doc.length, add)?;
            for (id, _) in doc.body.entries() {
                if path.get(id) == 0 {
                    record(id, 1)?;
                }
            }
            Ok(())
        })?;
        // Each path term appears in every document of the file.
        if documents > 0 {
            for (id, _) in FileView::new(bytes)?.path.entries() {
                record(id, documents)?;
            }
        }
        adjust(&mut self.documents, documents, add)
    }
}

// One record per file. Each count is a little-endian (u32 term, u32 TF).
// The file begins with path counts, followed by (start, end, length, counts).
// Counts have a u32 length prefix. Bodies can be read via borrowed slices.
fn push_number(out: &mut Vec<u8>, n: usize) -> io::Result<()> {
    out.extend_from_slice(&u32::try_from(n).map_err(io::Error::other)?.to_le_bytes());
    Ok(())
}

fn write_counts(
    out: &mut Vec<u8>,
    tokens: &[String],
    intern: &mut impl FnMut(&str) -> io::Result<u32>,
) -> io::Result<()> {
    let mut ids = Vec::with_capacity(tokens.len());
    for token in tokens {
        ids.push(intern(token)?);
    }
    ids.sort_unstable();
    let prefix = out.len();
    out.extend_from_slice(&[0; 4]);
    let mut pairs = 0u32;
    for group in ids.chunk_by(|a, b| a == b) {
        out.extend_from_slice(&group[0].to_le_bytes());
        push_number(out, group.len())?;
        pairs = pairs
            .checked_add(1)
            .ok_or_else(|| invalid("too many terms"))?;
    }
    out[prefix..prefix + 4].copy_from_slice(&pairs.to_le_bytes());
    Ok(())
}

fn build_file(
    source: &Source,
    root: &Path,
    mut intern: impl FnMut(&str) -> io::Result<u32>,
    trace: &mut Trace,
) -> io::Result<Vec<u8>> {
    let started = Instant::now();
    let mut blob = Vec::new();
    if let Some(text) = source.read(root)?.filter(|text| !text.is_empty()) {
        let path = tokenize(&source.path);
        write_counts(&mut blob, &path, &mut intern)?;
        trace.retokenized += 1;
        chunks(&text, |line, end_line, text| {
            let body = tokenize(text);
            push_number(&mut blob, line)?;
            push_number(&mut blob, end_line)?;
            push_number(
                &mut blob,
                path.len()
                    .checked_add(body.len())
                    .ok_or_else(|| invalid("document length overflow"))?,
            )?;
            write_counts(&mut blob, &body, &mut intern)
        })?;
    } else {
        push_number(&mut blob, 0)?;
    }
    blob.shrink_to_fit();
    trace.read_tokenize_encode_us += started.elapsed().as_micros();
    Ok(blob)
}

fn take<'a>(bytes: &mut &'a [u8], n: usize) -> io::Result<&'a [u8]> {
    let (head, rest) = bytes
        .split_at_checked(n)
        .ok_or_else(|| invalid("truncated file record"))?;
    *bytes = rest;
    Ok(head)
}

fn number(bytes: &mut &[u8]) -> io::Result<usize> {
    Ok(u32::from_le_bytes(take(bytes, 4)?.try_into().unwrap()) as usize)
}

#[derive(Clone, Copy)]
struct Counts<'a>(&'a [u8]);

impl<'a> Counts<'a> {
    fn read(bytes: &mut &'a [u8]) -> io::Result<Self> {
        let n = number(bytes)?
            .checked_mul(8)
            .ok_or_else(|| invalid("term count overflow"))?;
        Ok(Self(take(bytes, n)?))
    }

    fn entries(self) -> impl Iterator<Item = (u32, usize)> + 'a {
        self.0.as_chunks::<8>().0.iter().map(Self::decode)
    }

    fn decode(pair: &[u8; 8]) -> (u32, usize) {
        (
            u32::from_le_bytes(pair[..4].try_into().unwrap()),
            u32::from_le_bytes(pair[4..].try_into().unwrap()) as usize,
        )
    }

    fn get(self, id: u32) -> usize {
        let pairs = self.0.as_chunks::<8>().0;
        pairs
            .binary_search_by_key(&id, |pair| Self::decode(pair).0)
            .ok()
            .map_or(0, |i| Self::decode(&pairs[i]).1)
    }
}

struct Document<'a> {
    line: usize,
    end_line: usize,
    length: usize,
    body: Counts<'a>,
}

struct FileView<'a> {
    path: Counts<'a>,
    documents: &'a [u8],
}

impl<'a> FileView<'a> {
    fn new(mut bytes: &'a [u8]) -> io::Result<Self> {
        Ok(Self {
            path: Counts::read(&mut bytes)?,
            documents: bytes,
        })
    }

    fn visit(
        mut self,
        mut visitor: impl FnMut(Counts<'a>, Document<'a>) -> io::Result<()>,
    ) -> io::Result<()> {
        while !self.documents.is_empty() {
            let line = number(&mut self.documents)?;
            let end_line = number(&mut self.documents)?;
            let length = number(&mut self.documents)?;
            let body = Counts::read(&mut self.documents)?;
            if line == 0 || end_line < line {
                return Err(invalid("invalid line range in file record"));
            }
            visitor(
                self.path,
                Document {
                    line,
                    end_line,
                    length,
                    body,
                },
            )?;
        }
        Ok(())
    }
}

trait Store {
    fn query_term(&self, word: &str) -> io::Result<Option<(u32, usize)>>;
    fn dictionary(&self) -> io::Result<Vec<(u32, String, usize)>>;
    fn visit(
        &self,
        sources: &[Source],
        scope: &Scope<'_>,
        visitor: impl FnMut(usize, &[u8]) -> io::Result<()>,
    ) -> io::Result<()>;
}

fn rank(
    store: &impl Store,
    totals: Totals,
    sources: &[Source],
    terms: &[String],
    limit: usize,
    scope: &Scope<'_>,
) -> io::Result<Ranking> {
    let corpus = totals.corpus();
    let average = corpus.average();
    let mut query = Vec::new();
    for word in terms {
        if let Some((term, frequency)) = store.query_term(word)? {
            if frequency == 0 || frequency > corpus.documents {
                return Err(invalid("document frequency outside corpus"));
            }
            query.push((term, corpus.idf(frequency), 0));
        }
    }
    let mut ranking = Ranking::new(limit);
    if !query.is_empty() {
        store.visit(sources, scope, |i, bytes| {
            let file = FileView::new(bytes)?;
            for (term, _, tf) in &mut query {
                *tf = file.path.get(*term);
            }
            file.visit(|_, doc| {
                let mut score = 0.0;
                for &(term, idf, tf) in &query {
                    score += contribution(doc.body.get(term), tf, idf, doc.length, average);
                }
                ranking.record(i, doc.line, doc.end_line, score);
                Ok(())
            })
        })?;
    }
    Ok(ranking)
}

#[derive(Default)]
struct Words {
    ids: HashMap<Arc<str>, u32>,
    entries: Vec<Option<(Arc<str>, usize)>>,
    free: Vec<u32>,
    zeroed: Vec<u32>,
}

impl Words {
    fn intern(&mut self, word: &str) -> io::Result<u32> {
        if let Some(&id) = self.ids.get(word) {
            return Ok(id);
        }
        let word: Arc<str> = Arc::from(word);
        let id = if let Some(id) = self.free.pop() {
            self.entries[id as usize] = Some((word.clone(), 0));
            id
        } else {
            let id = u32::try_from(self.entries.len()).map_err(io::Error::other)?;
            self.entries.push(Some((word.clone(), 0)));
            id
        };
        self.ids.insert(word, id);
        Ok(id)
    }

    fn adjust(&mut self, id: u32, count: usize, add: bool) -> io::Result<()> {
        let (_, df) = self
            .entries
            .get_mut(id as usize)
            .and_then(Option::as_mut)
            .ok_or_else(|| invalid("unknown term ID"))?;
        adjust(df, count, add)?;
        if *df == 0 {
            self.zeroed.push(id);
        }
        Ok(())
    }

    fn reclaim(&mut self) {
        for id in self.zeroed.drain(..) {
            let slot = &mut self.entries[id as usize];
            if slot.as_ref().is_some_and(|(_, df)| *df == 0) {
                let (word, _) = slot.take().unwrap();
                self.ids.remove(word.as_ref());
                self.free.push(id);
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct Memory {
    sources: Vec<Source>,
    files: HashMap<String, Vec<u8>>,
    words: Words,
    totals: Totals,
    payload: usize,
}

impl Store for Memory {
    fn query_term(&self, word: &str) -> io::Result<Option<(u32, usize)>> {
        Ok(self.words.ids.get(word).map(|&id| {
            let (_, df) = self.words.entries[id as usize].as_ref().unwrap();
            (id, *df)
        }))
    }

    fn dictionary(&self) -> io::Result<Vec<(u32, String, usize)>> {
        Ok(self
            .words
            .entries
            .iter()
            .enumerate()
            .filter_map(|(id, entry)| {
                let (word, df) = entry.as_ref()?;
                Some((id as u32, word.to_string(), *df))
            })
            .collect())
    }

    fn visit(
        &self,
        sources: &[Source],
        scope: &Scope<'_>,
        mut visitor: impl FnMut(usize, &[u8]) -> io::Result<()>,
    ) -> io::Result<()> {
        for (i, source) in sources.iter().enumerate() {
            if scope.contains(&source.path) {
                visitor(
                    i,
                    self.files
                        .get(&source.path)
                        .ok_or_else(|| invalid("missing file"))?,
                )?;
            }
        }
        Ok(())
    }
}
