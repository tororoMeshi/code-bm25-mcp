//! Alternate search implementations for the Phase 3 executables.
use std::{
    cmp::Ordering,
    collections::{BinaryHeap, HashMap},
    fs, io,
    path::{Path, PathBuf},
    sync::Mutex,
};

mod compact;
mod streaming;

#[allow(dead_code)]
mod legacy {
    include!("../search.rs");

    pub(super) fn snapshot(root: &Path) -> io::Result<Vec<super::Source>> {
        Ok(manifest(root)?
            .into_iter()
            .map(|entry| super::Source {
                path: entry.path,
                hash: entry.hash,
            })
            .collect())
    }

    pub(super) fn tokens(text: &str) -> Vec<String> {
        tokenize(text)
    }

    pub(super) const LINES_PER_CHUNK: usize = CHUNK_LINES;
    pub(super) const SNIPPET_LENGTH: usize = SNIPPET_MAX;
}

pub(crate) use legacy::repository_hash;
pub use legacy::{append_usage, SearchResult, UsageRecord};
use legacy::{snapshot, tokens, LINES_PER_CHUNK, SNIPPET_LENGTH};

#[derive(PartialEq, Eq)]
struct Source {
    path: String,
    hash: String,
}

impl Source {
    fn read(&self, root: &Path) -> io::Result<Option<String>> {
        let bytes = fs::read(root.join(&self.path))?;
        if blake3::hash(&bytes).to_hex().as_str() != self.hash {
            return Err(io::Error::other(format!(
                "source changed during search: {}",
                self.path
            )));
        }
        Ok(String::from_utf8(bytes).ok())
    }
}

struct CorpusStats {
    documents: usize,
    total_length: usize,
}

impl CorpusStats {
    fn new() -> Self {
        Self {
            documents: 0,
            total_length: 0,
        }
    }

    fn record(&mut self, length: usize) {
        self.documents += 1;
        self.total_length += length;
    }

    fn average(&self) -> f64 {
        self.total_length as f64 / self.documents.max(1) as f64
    }

    fn idf(&self, frequency: usize) -> f64 {
        let n = self.documents as f64;
        let df = frequency as f64;
        ((n - df + 0.5) / (df + 0.5) + 1.0).ln()
    }
}

fn contribution(body: usize, path: usize, idf: f64, length: usize, average: f64) -> f64 {
    let tf = body as f64 + path as f64 * 3.0;
    if tf == 0.0 {
        return 0.0;
    }
    idf * tf * 2.2 / (tf + 1.2 * (1.0 - 0.75 + 0.75 * length as f64 / average))
}

fn chunks(
    text: &str,
    mut visit: impl FnMut(usize, usize, &str) -> io::Result<()>,
) -> io::Result<()> {
    let mut lines = text.lines().peekable();
    let mut start = 1;
    let mut chunk = String::new();
    while lines.peek().is_some() {
        chunk.clear();
        let mut count = 0;
        for line in lines.by_ref().take(LINES_PER_CHUNK) {
            if count > 0 {
                chunk.push('\n');
            }
            chunk.push_str(line);
            count += 1;
        }
        visit(start, start + count - 1, &chunk)?;
        start += count;
    }
    Ok(())
}

struct Scope<'a> {
    path: Option<&'a str>,
    prefix: Option<String>,
}

impl<'a> Scope<'a> {
    fn new(path: Option<&'a str>) -> Self {
        Self {
            path,
            prefix: path.map(|p| format!("{p}/")),
        }
    }

    fn contains(&self, path: &str) -> bool {
        self.path.is_none()
            || self.path == Some(path)
            || self.prefix.as_ref().is_some_and(|p| path.starts_with(p))
    }
}

#[derive(PartialEq)]
struct Hit {
    file: usize,
    line: usize,
    score: f64,
}

// Hits are finite and positive. The heap places the lowest-ranked hit first.
impl Eq for Hit {}

impl Ord for Hit {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .score
            .total_cmp(&self.score)
            .then_with(|| (self.file, self.line).cmp(&(other.file, other.line)))
    }
}

impl PartialOrd for Hit {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

struct Ranking {
    hits: BinaryHeap<Hit>,
    limit: usize,
}

impl Ranking {
    fn new(limit: usize) -> Self {
        Self {
            hits: BinaryHeap::new(),
            limit,
        }
    }

    fn record(&mut self, file: usize, line: usize, score: f64) {
        if score > 0.0 {
            let hit = Hit { file, line, score };
            if self.hits.len() < self.limit {
                self.hits.push(hit);
            } else if let Some(mut worst) = self.hits.peek_mut() {
                if hit < *worst {
                    *worst = hit;
                }
            }
        }
    }

    fn results(self, root: &Path, sources: &[Source]) -> io::Result<Vec<SearchResult>> {
        let hits = self.hits.into_sorted_vec();
        let mut by_source: Vec<_> = (0..hits.len()).collect();
        by_source.sort_unstable_by_key(|&i| (hits[i].file, hits[i].line));
        let mut snippets = vec![String::new(); hits.len()];
        for group in by_source.chunk_by(|&a, &b| hits[a].file == hits[b].file) {
            let source = &sources[hits[group[0]].file];
            let text = source
                .read(root)?
                .ok_or_else(|| io::Error::other("ranked source is not UTF-8"))?;
            let mut lines = text.lines();
            let mut next_line = 1;
            for &i in group {
                let start = hits[i].line;
                let snippet = lines
                    .by_ref()
                    .skip(start - next_line)
                    .take(LINES_PER_CHUNK)
                    .collect::<Vec<_>>()
                    .join("\n");
                snippets[i] = snippet.chars().take(SNIPPET_LENGTH).collect();
                next_line = start + LINES_PER_CHUNK;
            }
        }
        Ok(hits
            .into_iter()
            .zip(snippets)
            .map(|(hit, snippet)| SearchResult {
                path: sources[hit.file].path.clone(),
                line: hit.line,
                score: hit.score,
                snippet,
            })
            .collect())
    }
}

type Frequencies = HashMap<String, usize>;

#[derive(serde::Serialize)]
struct DocumentStats {
    path: String,
    line: usize,
    end_line: usize,
    length: usize,
    body_tf: Frequencies,
    path_tf: Frequencies,
}

fn report_stats(
    sources: &[Source],
    corpus: &CorpusStats,
    frequencies: Frequencies,
    documents: Vec<DocumentStats>,
) -> serde_json::Value {
    serde_json::json!({
        "manifest": sources.iter().map(|source| &source.path).collect::<Vec<_>>(),
        "document_count": corpus.documents,
        "document_frequency": frequencies,
        "average_length": corpus.average(),
        "documents": documents,
    })
}

pub enum IndexState {
    Reused,
    Rebuilt,
    Scanned,
}

pub struct SearchOutcome {
    pub results: Vec<SearchResult>,
    pub index: IndexState,
}

static RESIDENT: Mutex<Option<(PathBuf, compact::Index)>> = Mutex::new(None);

pub fn search(
    root: &Path,
    query: &str,
    top_k: usize,
    scope: Option<&str>,
) -> io::Result<SearchOutcome> {
    let terms = tokens(query);
    let scope = Scope::new(scope);
    if cfg!(feature = "phase3-stream") {
        let sources = snapshot(root)?;
        let (results, _) = streaming::search(root, &sources, &terms, top_k, &scope, false)?;
        return Ok(SearchOutcome {
            results,
            index: IndexState::Scanned,
        });
    }

    let mut slot = RESIDENT
        .lock()
        .map_err(|_| io::Error::other("index lock poisoned"))?;
    let sources = snapshot(root)?;
    let index = if slot
        .as_ref()
        .is_some_and(|(path, index)| path == root && index.sources == sources)
    {
        IndexState::Reused
    } else {
        // Release the previous index before allocating its replacement.
        *slot = None;
        *slot = Some((root.to_owned(), compact::Index::build(root, sources)?));
        IndexState::Rebuilt
    };
    let results = slot
        .as_ref()
        .unwrap()
        .1
        .search(root, &terms, top_k, &scope)?;
    Ok(SearchOutcome { results, index })
}

#[allow(dead_code)] // Compiled into the diagnostics executable only when used.
pub fn inspect(
    root: &Path,
    query: &str,
    scope: Option<&str>,
    stats: bool,
) -> io::Result<serde_json::Value> {
    let terms = tokens(query);
    let scope = Scope::new(scope);
    let sources = snapshot(root)?;
    let (results, report) = if cfg!(feature = "phase3-stream") {
        streaming::search(root, &sources, &terms, usize::MAX, &scope, stats)?
    } else {
        let index = compact::Index::build(root, sources)?;
        let results = index.search(root, &terms, usize::MAX, &scope)?;
        (results, stats.then(|| index.stats()))
    };
    let mut response = serde_json::json!({"query_tokens": terms, "results": results});
    if let Some(report) = report {
        response["stats"] = report;
    }
    Ok(response)
}
